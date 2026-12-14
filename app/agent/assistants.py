"""Bounded tool loop shared by temporary delegates and the on-demand supervisor."""
import json
import uuid
from dataclasses import replace
from types import SimpleNamespace

from langchain.messages import HumanMessage, SystemMessage, ToolMessage
from langchain.tools import tool
from app.agent.context.protocol import batch_error, retry_notice
from app.agent.context.window import MAX_MODEL_INPUT_TOKENS, estimated_tokens
from app.agent.usage import invoke
from app.agent.model import create_model
from app.agent.prompts import CHILD_PROMPT
from app.persistence import db
from app.persistence.coordination import connection, rows, stop_requested, event
from app.execution.jobs import Job, JobStopped, background_call
from app.security.approval import classify_call
from app.tools.builtin.files import read_file, list_files, search_text
from app.tools.builtin.edit import create_file, replace_text
from app.tools.builtin.shell import run_command
from app.integrations.python_env import listing


def children(task_id, run=None):
    return rows("""SELECT a.id AS agent_id,a.mode,a.used,a.budget,a.stop_requested,a.parent_run_id,
                r.id AS run_id,r.status,substr(r.question,1,400) AS task,
                substr(coalesce(r.answer,r.error,''),1,2400) AS result
                FROM agents a JOIN runs r ON r.agent_id=a.id WHERE a.task_id=?
                AND a.lifecycle='temporary' AND (? IS NULL OR a.parent_run_id=?)
                ORDER BY (r.status='running') DESC,a.id DESC LIMIT 20""",task_id,run,run)


def child(context, aid):
    result = rows("""SELECT a.id AS agent_id,a.used,a.budget,r.id AS run_id,r.status,
                r.answer,r.error FROM agents a JOIN runs r ON r.agent_id=a.id
                WHERE a.task_id=? AND a.parent_run_id=? AND a.id=? AND a.lifecycle='temporary'""",
                context.task_id,context.run_id,aid)
    if not result:
        raise ValueError("没有找到本轮的子 Agent")
    return result[0]


def notify_child(context, aid, message=None):
    record = child(context,aid)
    with connection(write=True) as conn:
        if not conn.execute("SELECT 1 FROM runs WHERE id=? AND status='running'",(record["run_id"],)).fetchone():
            raise ValueError("子 Agent 已经结束")
        if message is None:
            conn.execute("UPDATE agents SET stop_requested=1 WHERE id=?",(aid,))
            conn.execute("UPDATE jobs SET stop_requested=1 WHERE agent_id=? AND finished IS NULL",(aid,))
        else:
            if not message.strip() or len(message)>5000:
                raise ValueError("补充消息应为 1 到 5000 字")
            conn.execute("INSERT INTO messages(task_id,recipient,body,run_id) VALUES(?,?,?,?)",
                         (context.task_id,f"child-{aid}",message,record["run_id"]))
    return "已请求中断" if message is None else "已排队"


def _children_stopped(ctx):
    return stop_requested(ctx.task_id) or rows("SELECT stop_requested FROM agents WHERE id=?",
                                               ctx.agent_id)[0]["stop_requested"]


def _charge(ctx, supervisor):
    with connection(write=True) as conn:
        if not supervisor:
            # Reserve the final three calls for parent compaction, response and review.
            if not conn.execute("""UPDATE tasks SET child_calls=child_calls+1, model_calls_used=model_calls_used+1
                    WHERE id=? AND model_calls_used < min(max_model_calls, coalesce(
                    (SELECT t.start_usage+t.budget FROM turns t JOIN runs r ON r.turn_id=t.id
                     WHERE r.id=?),max_model_calls))-3""", (ctx.task_id,ctx.run_id)).rowcount:
                raise RuntimeError("主任务剩余预算已预留给收尾和验收")
        if not conn.execute("UPDATE agents SET used=used+1 WHERE id=? AND used<budget",
                           (ctx.agent_id,)).rowcount:
            raise RuntimeError("Agent 调用预算已用尽")


def _tools(ctx, supervisor):
    @tool
    def read_text(relative_path:str, start_line:int=1, max_lines:int=80):
        """读取当前仓库内的文本。"""
        return read_file(ctx.root,relative_path,start_line,max_lines)

    @tool
    def files():
        """列出当前仓库的文件。"""
        return list_files(ctx.root)[:500]

    @tool
    def search(keyword:str):
        """搜索仓库内的文本。"""
        return search_text(ctx.root,keyword,30)

    @tool
    def inspect_job(job_id:int):
        """查看本任务作业的启动路径、环境记录、时限和最新输出。"""
        return rows("""SELECT id,run_id,status,label,executable,environment,started,deadline,finished,exit_code,tail
                       FROM jobs WHERE task_id=? AND id=?""",ctx.task_id,job_id)

    @tool
    def python_environments():
        """查看当前选择及可用环境。选择可能与已启动的作业不同。"""
        return listing(ctx.root)

    @tool
    def gpu_status():
        """查询本机 NVIDIA GPU 的即时利用率和显存。整卡读数不能单独归因于某个训练作业。"""
        import os
        import subprocess
        from pathlib import Path
        system = Path(os.environ["SystemRoot"]) / "System32"
        program = system / "nvidia-smi.exe"
        if not program.is_file():
            return "未找到系统 NVIDIA 查询工具"
        result = subprocess.run([str(program), "--query-gpu=index,name,utilization.gpu,memory.used,memory.total",
            "--format=csv"], cwd=system, capture_output=True, timeout=15, text=True, errors="replace",
            env={**{k:os.environ[k] for k in ("SystemRoot","WINDIR","TEMP","TMP","PROGRAMDATA",
                 "ProgramFiles","USERPROFILE","LOCALAPPDATA","APPDATA","SystemDrive","ComSpec") if k in os.environ},
                 "PATH":str(system)})
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout)[-500:])
        return result.stdout[:1500]

    @tool
    def write_new(relative_path:str,content:str):
        """创建仓库内的新文本文件。"""
        return create_file(ctx.root,relative_path,content)

    @tool
    def edit_text(relative_path:str,old_text:str,new_text:str):
        """在仓库文本文件中替换一处唯一匹配的内容。"""
        return replace_text(ctx.root,relative_path,old_text,new_text)

    @tool
    def shell(argv:list[str],timeout_seconds:int=60):
        """沙箱命令参数数组。监管只能在无网络的只读仓库执行诊断，最长 120 秒。子任务最长 900 秒。"""
        if not argv or not 1 <= timeout_seconds <= (120 if supervisor else 900):
            raise ValueError("命令为空或超出时限")
        if classify_call({"name":"run_command","args":{"argv":argv}},ctx) != "allow":
            raise PermissionError("该命令需要交回执行 Agent 走审批流程")
        runtime = SimpleNamespace(context=ctx,tool_call_id=call_id[0])
        return Job(runtime,argv).execute(run_command,ctx.root,argv,timeout_seconds)

    call_id = [None]
    tools = [read_text, files, search, inspect_job, python_environments, shell]
    if supervisor:
        tools.append(gpu_status)
    if not supervisor and not ctx.readonly:
        tools.extend([write_new,edit_text])
    return {t.name:t for t in tools},call_id


def assistant_loop(ctx, model, messages, turns, supervisor=False, *, discussion=False):
    if supervisor or discussion:
        ctx = replace(ctx, readonly=True)
    tools, current = _tools(ctx,supervisor)
    if discussion:
        tools.pop("shell", None)
        if ctx.external_files:
            from app.tools.external import read_external_file_tool
            from app.tools.reference import list_reference_files, read_reference_file
            runtime = SimpleNamespace(context=ctx)

            @tool
            def materials(material_id: int, path: str = "", page_number: int = 1,
                          slide_number: int = 1, start_line: int = 1, offset: int = 0):
                """只读访问用户资料。按 materials 中的 id 读取文件，目录可留空 path 列出文件或传相对路径读取。"""
                if not 0 <= material_id < len(ctx.external_files):
                    raise ValueError("资料编号无效")
                if ctx.external_files[material_id].kind == "directory":
                    if not path:
                        return list_reference_files.func(runtime, material_id, offset)
                    return read_reference_file.func(runtime, material_id, path, page_number, slide_number, start_line)
                return read_external_file_tool.func(material_id, runtime, page_number, slide_number, start_line)

            tools[materials.name] = materials
    bound = model.bind_tools(list(tools.values()))
    fixed = len(messages)
    format_errors = 0
    for index in range(turns):
        if discussion and stop_requested(ctx.task_id):
            raise JobStopped("讨论已中断")
        if not supervisor and not discussion:
            if _children_stopped(ctx):
                raise JobStopped("子任务已中断")
            with connection(write=True) as conn:
                pending = conn.execute("""SELECT id,body FROM messages WHERE run_id=?
                    AND recipient=? AND status='queued' ORDER BY id""",
                    (ctx.run_id,f"child-{ctx.agent_id}")).fetchall()
                conn.executemany("UPDATE messages SET status='received' WHERE id=?",[(m[0],) for m in pending])
            messages.extend(HumanMessage(content=m["body"]) for m in pending)
        last = index == turns-1
        if last:
            messages.append(HumanMessage(content="请根据已有证据直接给出结论，说明未完成事项。"))
        while estimated_tokens(messages, tools=list(tools.values())) > MAX_MODEL_INPUT_TOKENS:
            if len(messages) <= fixed + 1:
                raise RuntimeError("检查上下文过长，请缩小检查范围")
            del messages[fixed]
            while len(messages)>fixed and isinstance(messages[fixed], ToolMessage):
                del messages[fixed]
        if not discussion and (not supervisor or index):
            _charge(ctx,supervisor)
        answer = invoke(model if last else bound,messages,"discussion" if discussion else "supervisor" if supervisor else "subagent",
                        run_id=ctx.run_id)
        if not supervisor and _children_stopped(ctx):
            raise JobStopped("讨论已暂停" if discussion else "子任务已中断")
        problem = batch_error(answer)
        if problem:
            format_errors += 1
            if last or format_errors > 2:
                raise RuntimeError(f"工具调用格式错误，{problem}。本批未执行。")
            messages.append(retry_notice(problem))
            continue
        format_errors = 0
        if not answer.tool_calls:
            if not supervisor and not discussion and not last and rows(
                "SELECT id FROM messages WHERE run_id=? AND status='queued'",ctx.run_id
            ):
                messages.append(answer)
                continue
            if not answer.content:
                raise RuntimeError("模型未返回内容")
            return str(answer.content),index+1
        if last:
            raise RuntimeError("预算用尽，未返回子任务结论")
        messages.append(answer)
        for n, call in enumerate(answer.tool_calls):
            if not supervisor and _children_stopped(ctx):
                raise JobStopped("讨论已暂停" if discussion else "子任务已中断")
            current[0] = call["id"]
            try:
                if n >= 6:
                    raise ValueError("单次最多执行 6 个工具")
                result = tools[call["name"]].invoke(call["args"])
                status = "success"
                if call["name"] == "shell" and result.get("exit_code") != 0:
                    status = "error"
                text = json.dumps(result,ensure_ascii=False,default=str)[:7000]
            except Exception as exc:
                text,status = str(exc)[:1000],"error"
            db.save_tool_calls(ctx.run_id,[dict(tool_call_id=call["id"],tool_name=call["name"],
                              arguments=call["args"],result=text,status=status)])
            messages.append(ToolMessage(content=text,tool_call_id=call["id"],status=status))
    raise RuntimeError("调用预算不足")


def _worker(ctx, task):
    try:
        mode = "当前仓库只读，禁止写入。" if ctx.readonly else "Shell 输出路径须与其他作业分开。"
        messages = [
            SystemMessage(content=f"{CHILD_PROMPT}\n{mode}本次最多调用模型 {ctx.max_model_calls} 次。"),
            HumanMessage(content=task),
        ]
        answer,used = assistant_loop(ctx,create_model(timeout=180,max_retries=0),messages,ctx.max_model_calls)
        db.finish_run(ctx.run_id,answer,used)
    except Exception as exc:
        db.fail_run(ctx.run_id,str(exc),paused=isinstance(exc,JobStopped))
    finally:
        with connection() as conn:
            conn.execute("""UPDATE messages SET status=CASE WHEN status='received' THEN 'processed'
                            ELSE 'blocked' END WHERE run_id=? AND recipient=?""",
                         (ctx.run_id,f"child-{ctx.agent_id}"))
        event(ctx.task_id,"subagent",f"子 Agent #{ctx.agent_id} 已结束，可查看结果")


def spawn(context,task,mode,budget):
    if mode not in ("inherit","readonly","isolated") or not 1<=budget<=30 or not 0<len(task.strip())<=8000:
        raise ValueError("请指定有效任务、沙箱模式及 1 到 30 次预算")
    if not context.task_id or not context.run_id or stop_requested(context.task_id):
        raise ValueError("仅运行中的长任务可以分派工作")
    tid,rid=context.task_id,context.run_id
    key="child-"+uuid.uuid4().hex
    with connection(write=True) as conn:
        parent = conn.execute("""SELECT a.id FROM agents a JOIN runs r ON r.agent_id=a.id
            WHERE r.id=? AND r.task_id=? AND a.role='executor' AND r.status='running'""",(rid,tid)).fetchone()
        if not parent:
            raise PermissionError("仅执行 Agent 可创建临时子 Agent")
        count = conn.execute("""SELECT count(*) FROM runs r JOIN agents a ON a.id=r.agent_id
            WHERE a.task_id=? AND a.lifecycle='temporary' AND r.status='running'""",(tid,)).fetchone()[0]
        if count>=3:
            raise ValueError("已有 3 个子 Agent 在运行，请先等待结果")
        available=conn.execute("SELECT min(max_model_calls,coalesce((SELECT start_usage+budget FROM turns WHERE id=?),max_model_calls))-model_calls_used-3 FROM tasks WHERE id=?", (rid,tid)).fetchone()[0]
        if available<=0:
            raise ValueError("剩余预算只够主任务收尾")
        budget=min(budget,available)
        aid=conn.execute("""INSERT INTO agents(task_id,role,thread_id,parent_agent_id,lifecycle,
            budget,mode,parent_run_id) VALUES(?,?,?,?,'temporary',?,?,?)""",
            (tid,key,key,parent[0],budget,mode,rid)).lastrowid
        child_run=conn.execute("""INSERT INTO runs(task_id,agent_id,repo_path,question,status,trigger_type)
            VALUES(?,?,?,?,'running','delegated')""",(tid,aid,str(context.root),task)).lastrowid
    owner = f"task-{tid}-run-{rid}" if mode=="inherit" else key
    ctx=replace(context,run_id=child_run,agent_id=aid,sandbox_scope=owner,
                readonly=mode=="readonly",max_model_calls=budget)
    background_call(rid,_worker,ctx,task)
    return {"agent_id":aid,"run_id":child_run,"budget":budget,"mode":mode}
