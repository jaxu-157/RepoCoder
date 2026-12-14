import React, {useEffect, useRef, useState} from "react";
import {createRoot} from "react-dom/client";
import ReactMarkdown from "react-markdown";
import {
  ArrowRight, ArrowUp, Check, ChevronRight, Circle,
  Code2, FileCode2, FileText, Folder, FolderOpen, GitBranch, GitCompareArrows,
  History, Layers3, ListChecks, LoaderCircle, LockKeyhole, Maximize2, Menu, MessageSquare,
  PanelRight, Paperclip, Plus, RefreshCw, Search, Settings2, ShieldAlert, Terminal,
  X, Zap,
} from "lucide-react";
import "./style.css";

const emptyHome = {tasks: [], quick: [], job: null, default_budget: 500};
const statusText = {
  waiting: "等待回复", active: "可继续", running: "执行中", completed: "已完成", replied: "已回复", awaiting_approval: "待审批",
  paused: "已暂停", failed: "失败", blocked: "已阻塞", budget_limited: "预算已用尽", interrupted: "已中断",
};
const basename = (path = "") => path.split(/[\\/]/).filter(Boolean).at(-1) || path;
const display = value => typeof value === "string" ? value : JSON.stringify(value, null, 2);

async function api(path, body) {
  const headers = {"X-RepoCoder-Workbench": "1"};
  const options = body === undefined ? {headers} : {
    method: "POST", headers: {...headers, "Content-Type": "application/json"},
    body: JSON.stringify(body),
  };
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请检查表单内容");
  return data;
}

function Status({value}) {
  return <span className={"status " + value}><i/>{statusText[value] || value}</span>;
}

function usePoll(path, interval, version) {
  const [result, setResult] = useState({});
  useEffect(() => {
    if (!path) return;
    let stopped = false;
    let timer;
    async function fetchValue() {
      try {
        const value = await api(path);
        if (!stopped) setResult({path, value});
      } catch (error) {
        if (!stopped) setResult(previous => ({
          path, error: error.message, value: previous.path === path ? previous.value : undefined,
        }));
      } finally {
        if (!stopped && interval) timer = setTimeout(fetchValue, interval);
      }
    }
    fetchValue();
    return () => { stopped = true; clearTimeout(timer); };
  }, [path, interval, version]);
  return result.path === path ? result : {};
}

function Sidebar({home, selection, select, onNew, visible}) {
  const [query, setQuery] = useState("");
  const needle = query.trim().toLowerCase();
  const matches = (label, path) => (label + " " + path).toLowerCase().includes(needle);
  const tasks = home.tasks.filter(item => matches(item.objective, item.repo_path));
  const quick = [...home.quick].reverse().filter(item => matches(item.question, item.repo_path));
  const row = (item, kind) => {
    const active = selection?.kind === kind && selection?.id === item.id;
    const state = kind === "task" ? ["awaiting_approval", "failed", "paused", "interrupted"].includes(item.run_status) ? item.run_status
      : item.run_status === "running" || home.job?.task_id === item.id && home.job.status === "running" ? "running" : item.status : item.status;
    const Icon = kind === "task" ? MessageSquare : Zap;
    return <button key={item.id} className={"history-row" + (active ? " selected" : "")}
      onClick={() => select({kind, id: item.id})} title={item.objective || item.question}>
      <Icon size={15}/><span><strong>{item.objective || item.question}</strong>
      <small>{item.thread_id ? "会话 #" + item.thread_id + " · " : ""}{basename(item.repo_path)}</small></span>
      {["running", "awaiting_approval", "failed"].includes(state) && <i aria-label={statusText[state]} className={"dot " + state}/>}
    </button>;
  };
  return <aside className={"sidebar" + (visible ? " reveal" : "")}>
    <div className="brand"><span className="brand-mark"><Code2 size={20}/></span>
      <span><strong>RepoCoder</strong><small>工作台</small></span></div>
    <button className="new-task" onClick={onNew}><Plus size={18}/>新建会话</button>
    <label className="search"><Search size={16}/><input value={query} onChange={e => setQuery(e.target.value)}
      placeholder="搜索任务或仓库" aria-label="搜索任务或仓库"/></label>
    <nav className="history">
      <div className="nav-heading"><History size={14}/> 历史记录 <span>{tasks.length}</span></div>
      {tasks.length ? tasks.map(item => row(item, "task")) : <p className="nav-empty">{needle ? "无匹配任务" : "暂无任务"}</p>}
      {quick.length > 0 && <div className="nav-heading"><Zap size={14}/> 快速问答 <span>{quick.length}</span></div>}
      {quick.map(item => row(item, "quick"))}
    </nav>
    <footer><i/> 本机工作台</footer>
  </aside>;
}

function Picker({purpose, initial, onClose, onChoose}) {
  const isFile = purpose === "file";
  const [data, setData] = useState(null);
  const [location, setLocation] = useState(initial || "");
  const [chosen, setChosen] = useState("");
  const [mode, setMode] = useState("read");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const alive = useRef(true);
  async function browse(path) {
    setLoading(true);
    setError("");
    try {
      const next = await api("browse?" + new URLSearchParams({path, files: String(isFile)}));
      if (!alive.current) return;
      setData(next);
      setLocation(next.path);
      setChosen("");
    } catch (err) { if (alive.current) setError(err.message); }
    finally { if (alive.current) setLoading(false); }
  }
  useEffect(() => {
    alive.current = true;
    browse(initial || "");
    const escape = event => { if (event.key === "Escape") onClose(); };
    window.addEventListener("keydown", escape);
    return () => { alive.current = false; window.removeEventListener("keydown", escape); };
  }, []);
  const label = purpose === "repo" ? "选择主仓库" : isFile ? "添加文件资料" : "添加可用文件夹";
  const chosenPath = isFile ? chosen : data?.path;
  const folderSubmit = () => browse(location.trim());
  return <div className="overlay" onMouseDown={e => {if (e.target === e.currentTarget) onClose();}}>
    <section className="dialog" role="dialog" aria-modal="true" aria-labelledby="picker-title">
      <header><FolderOpen size={20}/><h2 id="picker-title">{label}</h2>
        <button className="icon end" onClick={onClose} aria-label="关闭"><X size={19}/></button></header>
      <form className="location" onSubmit={e => {e.preventDefault(); folderSubmit();}}>
        <button className="icon" type="button" disabled={!data || data.parent === data.path || loading}
          aria-label="上级文件夹" onClick={() => browse(data.parent)}><ArrowUp size={17}/></button>
        <input value={location} onChange={e => setLocation(e.target.value)} disabled={loading}
          placeholder="输入目录路径" aria-label="目录路径"/>
        <button type="submit" className="button" disabled={loading}>前往</button>
      </form>
      <div className="shortcuts"><button disabled={loading} onClick={() => browse(data?.home || "")}>主目录</button>
        {data && <button disabled={loading} onClick={() => browse(data.desktop)}>桌面</button>}</div>
      {error && <p className="dialog-error" role="alert">{error}</p>}
      <div className="picker-entries">
        {loading ? <p className="muted">读取目录中…</p> : data?.entries.map(entry =>
          <button key={entry.path} className={entry.path === chosen ? "chosen" : ""}
            onClick={() => entry.directory ? browse(entry.path) : setChosen(entry.path)}>
            {entry.directory ? <Folder size={17}/> : <FileText size={16}/>}<span>{entry.name}</span>
            {entry.directory && <ChevronRight size={15}/>}
          </button>)}
        {!loading && !data?.entries.length && <p className="muted">此处没有可选项目。</p>}
      </div>
      {purpose !== "repo" && <fieldset className="mode">
        <legend>访问权限</legend>
        <label className={mode === "read" ? "checked" : ""}><input type="radio" name="mode" checked={mode === "read"}
          onChange={() => setMode("read")}/><LockKeyhole size={15}/>只读</label>
        <label className={mode === "write" ? "checked" : ""}><input type="radio" name="mode" checked={mode === "write"}
          onChange={() => setMode("write")}/><FileCode2 size={15}/>读写</label>
        {mode === "write" && <p>{isFile ? "Agent 可以修改此 UTF-8 文本文件。" : "Agent 可以在此目录内创建和修改 UTF-8 文本文件。"}</p>}
      </fieldset>}
      <footer><span title={chosenPath}>{chosenPath ? basename(chosenPath) : "请选择文件"}</span>
        <button className="button" onClick={onClose}>取消</button>
        <button className="primary" disabled={!chosenPath || loading}
          onClick={() => onChoose({path: chosenPath, mode, kind: isFile ? "file" : "directory"})}>
          {purpose === "repo" ? "选择此文件夹" : "添加"}</button>
      </footer>
    </section>
  </div>;
}

function ApprovalCard({run, onApproval, busy}) {
  const request = run.approval_request;
  return <section className="approval">
    <div className="approval-title"><ShieldAlert size={19}/><strong>等待批准</strong><span>运行 #{run.id}</span></div>
    <p>{request.reason}</p><small>{request.workspace}</small>
    {request.calls.map((call, index) => <details key={call.id || index} open={request.restricted_ids.includes(call.id)}>
      <summary>{call.name}</summary><pre>{display(call.args)}</pre>
    </details>)}
    <div className="approval-actions">
      <button className="button" disabled={busy} onClick={() => onApproval(run.id, false)}>拒绝</button>
      <button className="primary" disabled={busy} onClick={() => onApproval(run.id, true)}>批准并继续</button>
    </div>
  </section>;
}

const toolLabels = {run_command: "运行命令", git_status: "检查 Git 状态", git_diff: "检查改动",
  update_plan: "更新计划", read_file: "读取文件", search_text: "搜索代码",
  replace_text: "更新文件", apply_edits: "编辑文件", create_file: "创建文件"};

function ToolTrace({run, expanded, version}) {
  const [open, setOpen] = useState(expanded);
  const running = run.status === "running" || run.status === "awaiting_approval";
  const {value, error} = usePoll(open ? "runs/" + run.id : null, running ? 1700 : 0, version);
  return <details className="trace" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary><Terminal size={15}/> 工具记录 {value && <span>{value.tools.length}</span>}</summary>
    {error && <p className="muted">{error}</p>}
    {value && !value.tools.length && <p className="muted">暂无工具结果。</p>}
    {value?.tools.map(item => {
      const decision = value.approvals.find(row => row.tool_call_id === item.tool_call_id);
      let exit;
      if (item.tool_name === "run_command") {
        try { exit = (typeof item.result === "string" ? JSON.parse(item.result) : item.result)?.exit_code; }
        catch { /* Non-JSON tool error. */ }
      }
      const failed = item.status !== "success" || exit === null || (exit !== undefined && exit !== 0);
      return <details className="tool-row" key={item.id}>
        <summary>{failed ? <Circle size={13} className="tool-error"/> : <Check size={13}/>}
          <span>{toolLabels[item.tool_name] || item.tool_name}</span>
          {exit !== undefined && <small>{item.status === "cancelled" ? "已停止" : exit === null ? "超时" : "退出码 " + exit}</small>}
          {decision && <small>{decision.decision}</small>}
        </summary>
        <pre>{display(item.arguments)}</pre><pre>{display(item.result)}</pre>
      </details>;
    })}
  </details>;
}

function RunEntry({run, latest, busy, approve, version, interrupted, pendingTools}) {
  const status = interrupted ? "interrupted" : run.status;
  return <article className="run">
    <div className="user-message"><div>{run.question}</div></div>
    <div className="run-meta"><span className="small-mark"><Code2 size={15}/></span><strong>RepoCoder</strong><Status value={status === "completed" ? "replied" : status}/></div>
    <ToolTrace run={{...run, status}} expanded={latest && status === "failed"} version={version + status}/>
    {run.approval_request && run.status === "awaiting_approval" &&
      <ApprovalCard run={run} onApproval={approve} busy={busy}/>}
    {run.error && <p className={status === "paused" ? "muted" : "error"} role="alert">{run.error}</p>}
    {run.draft_answer && run.draft_answer!==run.answer && (run.status==="failed" || (run.status==="completed" && latest && interrupted===false && run.draft_answer.length>2*(run.answer?.length||0))) && <details open={run.status==="failed"}><summary>未验收的答复草稿</summary><div className="markdown"><ReactMarkdown>{run.draft_answer}</ReactMarkdown></div></details>}
    {run.answer && <div className="markdown"><ReactMarkdown>{run.answer}</ReactMarkdown></div>}
    {status === "running" && <p className="working"><LoaderCircle size={15}/>
      {run.trigger_type === "discuss" ? "正在思考…" : pendingTools?.length ? pendingTools.map(name => toolLabels[name] || name).join(" · ") : "正在执行"}</p>}
  </article>;
}

function Changes({scope, version}) {
  const [selected, setSelected] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [expanded, setExpanded] = useState(false);
  const {value, error} = usePoll(scope ? "changes?" + scope : null, 0, version + refresh);
  const patch = usePoll(scope && selected ? "changes?" + scope + "&" + new URLSearchParams({path: selected}) : null, 0, version + refresh);
  useEffect(() => { setSelected(""); setExpanded(false); }, [scope]);
  const diffContent = <div className="diff-body">{patch.value?.patch ? patch.value.patch.split("\n").map((line, i) =>
    <div key={i} className={line.startsWith("+++") || line.startsWith("---") ? "diff-meta" :
      line[0] === "+" ? "added" : line[0] === "-" ? "removed" : line.startsWith("@@") ? "hunk" : ""}>{line || " "}</div>)
    : <p>{patch.error || patch.value?.message || (patch.value ? "无文本改动。" : "读取 diff…")}</p>}</div>;
  return <div className="changes">
    <button className="button refresh" disabled={!scope} onClick={() => setRefresh(refresh + 1)}><RefreshCw size={14}/>刷新改动</button>
    {error ? <p className="muted">{error}</p> : !value?.files.length && <p className="muted">{scope && !value ? "读取改动…" : "当前没有 Git 改动。"}</p>}
    {value?.files.map(file => <button key={file.path} className={"change-row " + (selected === file.path ? "chosen" : "")}
      onClick={() => setSelected(file.path === selected ? "" : file.path)} title={file.path}>
      <FileCode2 size={16}/><span>{file.path}</span><code>{file.status === "??" ? "A" : file.status.trim()}</code>
    </button>)}
    {selected && <div className="diff"><header>{selected}
      <button className="icon end" onClick={() => setExpanded(true)} aria-label="放大 diff"><Maximize2 size={14}/></button></header>
      {diffContent}
      {patch.value?.truncated && <small>预览已截断</small>}
    </div>}
    {selected && expanded && <div className="overlay" onMouseDown={event => {if (event.target === event.currentTarget) setExpanded(false);}}>
      <section className="dialog diff-dialog" role="dialog" aria-modal="true" aria-label="文件改动">
        <header><GitCompareArrows size={19}/><h2>{selected}</h2>
          <button className="icon end" onClick={() => setExpanded(false)} aria-label="关闭改动"><X size={18}/></button></header>
        {diffContent}
      </section>
    </div>}
  </div>;
}

function PythonEnvironment({taskId, busy}) {
  const [refresh, setRefresh] = useState(0);
  const [pending, setPending] = useState(false);
  const [msg, setMsg] = useState("");
  const url = "tasks/" + taskId + "/python";
  const result = usePoll(url, 0, refresh + "-" + busy);
  const data = result.value;
  const current = data?.environments.find(e => e.id === data.selected);
  const labels = {project:"项目", managed:"项目专属", conda:"Conda", system:"系统", repocoder:"RepoCoder"};
  const describe = env => labels[env.kind] + " · " + env.version + " · " +
    (env.kind === "conda" ? basename(env.python.split(/[\\/]/).slice(0,-1).join("/")) + " · " : "") +
    (env.torch ? "torch " + env.torch : "未装 torch");
  async function change(id, inspect=false) {
    setPending(true); setMsg(inspect ? "正在沙箱内检测…" : "");
    try {
      const res = await api(url + (inspect ? "/inspect" : ""), {environment_id:id});
      if (inspect) setMsg(res.torch_error || (res.gpu_compute ? "计算通过 · " + res.gpu :
          res.torch ? "CUDA 不可用" : "未安装 PyTorch"));
      else setRefresh(v => v + 1);
    } catch(err) { setMsg(err.message); }
    finally { setPending(false); }
  }
  useEffect(() => { if (busy) setMsg(""); }, [busy]);
  return <section className="python-env">
    <div className="panel-heading"><Terminal size={16}/><h3>Python 环境</h3>
      <button type="button" className="icon end" aria-label="刷新环境" disabled={pending}
        onClick={() => {setMsg(""); setRefresh(v => v + 1);}}><RefreshCw size={14}/></button></div>
    {data && <>
      <select aria-label="仓库 Python 环境" disabled={busy || pending} value={data.automatic ? "auto" : data.selected || ""}
         onChange={e => change(e.target.value)}>
        {!data.selected && <option value="" disabled>原环境已失效，请重选</option>}
        <option value="auto">自动选择 · 优先复用</option>
        {data.environments.map(env => <option key={env.id} value={env.id} title={env.python}>{describe(env)}</option>)}
      </select>
      {current && <><strong>{describe(current)}</strong><small>{current.python}</small>
        <button className="button" type="button" disabled={pending || busy}
          onClick={() => change(current.id,true)}>检测 Python 和 GPU</button></>}
    </>}
    {(msg || result.error) && <small role="status">{msg || result.error}</small>}
  </section>;
}

function Workspace({repo, taskId, busy, materials, openPicker, removeDraft, editable, scope, version, visible, close}) {
  const [tab, setTab] = useState("workspace");
  useEffect(() => setTab("workspace"), [scope]);
  const folders = materials.filter(item => item.kind === "directory");
  const files = materials.filter(item => item.kind !== "directory");
  const section = (label, list, kind, Icon) => <section>
    <div className="panel-heading"><Icon size={16}/><h3>{label}</h3>
      <button className="icon end" disabled={!editable} onClick={() => openPicker(kind)}
        aria-label={kind === "file" ? "添加文件资料" : "添加可用文件夹"}><Plus size={17}/></button></div>
    {list.map(item => <div className="material" key={item.path} title={item.path}>
      <span>{basename(item.path)}</span><small className={item.mode === "write" ? "writable" : ""}>{item.mode === "write" ? "读写" : "只读"}</small>
      {removeDraft && <button className="icon" onClick={() => removeDraft(item.path)} aria-label={"移除 " + basename(item.path)}><X size={13}/></button>}
    </div>)}
    {!list.length && <p className="muted panel-empty">尚未添加</p>}
  </section>;
  return <aside className={"workspace" + (visible ? " reveal" : "")}>
    <div className="panel-tabs"><button className={tab === "workspace" ? "active" : ""} onClick={() => setTab("workspace")}><Layers3 size={15}/>工作区</button>
      <button className={tab === "changes" ? "active" : ""} onClick={() => setTab("changes")}><GitCompareArrows size={15}/>改动</button>
      <button className="icon end close-panel" onClick={close} aria-label="关闭工作区"><X size={18}/></button></div>
    {tab === "changes" ? <Changes scope={scope} version={version}/> : <div className="panel-body">
      <section><div className="panel-heading"><GitBranch size={16}/><h3>主仓库</h3></div>
        {repo ? <div className="repo-card"><Folder size={17}/><div><strong>{basename(repo)}</strong><small title={repo}>{repo}</small></div></div>
          : <button className="button choose-repo" onClick={() => openPicker("repo")} disabled={!editable}><FolderOpen size={16}/>选择主仓库</button>}
      </section>
      {taskId && <PythonEnvironment key={taskId} taskId={taskId} busy={busy}/>}
      {section("可用文件夹", folders, "directory", Folder)}
      {section("文件资料", files, "file", Paperclip)}
    </div>}
  </aside>;
}

function Plan({progress, task}) {
  const plan = progress?.plan || [];
  const criteria = progress?.acceptance_criteria || task?.acceptance_criteria || [];
  if (!plan.length && !criteria.length) return null;
  const finished = plan.filter(item => item.status === "completed").length;
  return <details className="plan">
    <summary><ListChecks size={17}/>任务计划 {plan.length > 0 && <span>{finished}/{plan.length}</span>}</summary>
    {plan.map((step, i) => <div className={"plan-step " + step.status} key={i}>
      {step.status === "completed" ? <Check size={15}/> : <Circle size={13}/>} {step.step}</div>)}
    {criteria.length > 0 && <details className="criteria"><summary>验收要求</summary>
      <ul>{criteria.map((item, i) => <li key={i}>{item}</li>)}</ul></details>}
    {task?.progress_summary && <p className="muted">{task.progress_summary}</p>}
  </details>;
}

function TaskTools({taskId, busy, version, onPromote}) {
  const [review, setReview] = useState(null);
  const [checking, setChecking] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const path = "tasks/" + taskId + "/task-tools";
  const tools = usePoll(path, 0, version);

  async function preview(name) {
    setChecking(true);
    setReview(null);
    setMessage("");
    setError("");
    try {
      const item = await api(path + "/" + encodeURIComponent(name));
      setReview({...item, taskName: name});
    } catch (err) {
      setError(err.message);
    } finally {
      setChecking(false);
    }
  }

  async function promote() {
    const published = await onPromote(() => api(
      path + "/" + encodeURIComponent(review.taskName) + "/promote",
      {digest: review.digest},
    ));
    if (published) {
      setReview(null);
      setMessage("已晋升 " + published.name);
    }
  }

  return <div className="task-tools">
    <p className="muted">审查当前任务已启用的工具，确认后发布为跨任务可用的工具。</p>
    {(error || tools.error) && <p className="error" role="alert">{error || tools.error}</p>}
    {message && <p role="status">{message}</p>}
    {tools.value?.length === 0 && <p className="muted">当前任务没有已启用的工具。</p>}
    {tools.value?.map(name => <button className="button" key={name}
      disabled={busy || checking} onClick={() => preview(name)}>审查 {name}</button>)}
    {review && <section aria-label="晋升审查">
      <p><strong>{review.name}</strong> {review.description}</p>
      <details open><summary>工具代码</summary><pre>{review.source}</pre></details>
      <details><summary>参数和测试</summary>
        <pre>{display({parameters: review.parameters, tests: review.tests})}</pre>
      </details>
      <p className="muted">确认工具在其适用场景中可复用，且不依赖当前任务的私有路径、数据或密钥。</p>
      <button className="primary" disabled={busy} onClick={promote}>
        {busy ? "正在验证…" : "确认晋升并重跑测试"}
      </button>
      <button className="button" disabled={busy} onClick={() => setReview(null)}>取消</button>
    </section>}
  </div>;
}

const jobLabels = {queued:"等待资源", paused:"已暂停", running:"运行中", starting:"启动中", stopping:"停止中", completed:"已完成", failed:"失败",
  cancelled:"用户已停止", timed_out:"超时", lost:"失联", interrupted:"已中断"};
const delivery = {interrupted:"已中断",queued:"排队中", received:"已读取", processed:"已处理", blocked:"遇到阻塞"};
const duration = seconds => seconds >= 3600 ? Math.floor(seconds/3600) + "小时" + Math.floor(seconds%3600/60) + "分"
  : seconds >= 60 ? Math.floor(seconds/60) + "分" + seconds%60 + "秒" : seconds + "秒";

function Monitor({info, taskId, act, waiting}) {
  const control = (job, action) => {
    if (action === "stop" && !window.confirm("停止作业 #" + job.id + "？未保存的训练进度可能丢失。")) return;
    act(() => api("tasks/" + taskId + "/jobs/" + job.id, {action, seconds:3600}));
  };
  return <details className="monitor">
    <summary>{info.jobs.some(j => j.deadline_near && j.status === "running") ? "作业即将超时，展开可延时"
      : info.jobs.some(j => !j.finished) ? "查看运行中的作业" : "运行详情"}</summary>
    {info.children?.length > 0 && <details className="agent-list">
      <summary>临时子 Agent · {info.children.filter(a => a.status === "running").length} 个运行中</summary>
      {info.children.map(a => <div key={a.agent_id}>
        <b>#{a.agent_id} · {jobLabels[a.status] || a.status} · {{inherit:"继承权限",readonly:"只读",isolated:"独立身份"}[a.mode]}</b>
        <p>{a.task} · 调用 {a.used}/{a.budget}</p>{a.result && <pre>{a.result}</pre>}
      </div>)}
    </details>}
    {info.jobs.filter((j, i) => !j.finished || !i).map(j => <div key={j.id}>
      <div className="job-line"><b>运行 #{j.run_id} · 作业 #{j.id} · {j.role === "supervisor" ? "监管" : j.role?.startsWith("child-") ? "子 Agent #"+j.agent_id : "执行"} · {jobLabels[j.status]}</b>
        <span>已用 {duration(j.elapsed)}{j.remaining != null && " · 时限剩余 " + duration(j.remaining)}</span>
        {["queued","starting"].includes(j.status) && <button className="button" onClick={() => control(j,"stop")}>停止</button>}
        {j.status === "running" && <>
          <button className="button" onClick={() => control(j,"extend")}>延长 1 小时</button>
          <button className="button" onClick={() => control(j,"stop")}>停止</button></>}
      </div>
      {!j.finished && <p>{j.tail ? "距上次输出 " : "尚无输出，已等待 "}{duration(j.silent)}
        {j.deadline_near && " · 即将超时"}</p>}
      <details><summary>查看命令和最近输出</summary><pre>{[j.executable, j.label, j.tail].filter(Boolean).join("\n")}</pre></details>
    </div>)}
    {info.legacy && <p>旧版正在执行，无法接管实时输出或时限。追加指令会保留，待旧版结束后请在新版继续。</p>}
    {info.messages.length > 0 && <details><summary>追加指令 · {info.queued} 条排队</summary>
      {info.messages.map(m => <p key={m.id}>#{m.id} · {delivery[m.status]}　{m.body}</p>)}</details>}
    {info.events.length > 0 && <details><summary>运行记录</summary>
      {info.events.map(e => <p key={e.id}>{e.created_at} UTC　{e.detail}</p>)}</details>}
    {info.usage.length > 0 && <details><summary>模型调用明细</summary>
      {info.usage.map(u => <p key={u.purpose}>{u.purpose} · {u.calls} 次 · 输入 {u.inputs ?? "未知"} · 输出 {u.outputs ?? "未知"} tokens</p>)}</details>}
    {waiting && <p>执行 Agent 等待审批，追加指令将在恢复后读取。</p>}
  </details>;
}

function App() {
  const [selection, setSelection] = useState(() => {
    try { return JSON.parse(localStorage.getItem("repocoder.selection")); } catch { return null; }
  });
  const [submitted, setSubmitted] = useState(null);
  const [recipient, setRecipient] = useState("exec");
  const [asking, setAsking] = useState(null);
  const [turnBudget, setTurnBudget] = useState("");
  const [watchBudget, setWatchBudget] = useState("");
  const [repo, setRepo] = useState("");
  const [materials, setMaterials] = useState([]);
  const [prompt, setPrompt] = useState("");
  const [budget, setBudget] = useState("");
  const [criteria, setCriteria] = useState("");
  const [picker, setPicker] = useState(null);
  const [version, setVersion] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [showSidebar, setShowSidebar] = useState(false);
  const [showWorkspace, setShowWorkspace] = useState(false);
  const [showTaskTools, setShowTaskTools] = useState(false);
  const mid = useRef();
  const homeResult = usePoll("home", 1500, version);
  const home = homeResult.value || emptyHome;
  const job = home.job;
  const quickBusy = job?.status === "running";
  const isNew = !selection;
  const taskId = selection?.kind === "task" ? selection.id : null;
  const quickId = selection?.kind === "quick" ? selection.id : null;
  const taskResult = usePoll(taskId ? "tasks/" + taskId : null, 2000, version + String(job?.status));
  const quickResult = usePoll(quickId ? "runs/" + quickId : null, quickBusy ? 1500 : 0, version + String(job?.status));
  const task = taskResult.value?.task;
  const conversationId = task?.thread_id || quickResult.value?.run?.thread_id;
  const thread = usePoll(conversationId ? "threads/"+conversationId : null, 0, version+String(taskId||quickId)+String(job?.status));
  const progress = taskResult.value?.progress;
  const quick = quickResult.value?.run;
  const runs = taskResult.value?.runs || (quick ? [quick] : []);
  const awaiting = runs.some(run => run.status === "awaiting_approval");
  const info = taskResult.value?.monitor;
  const supervisors = taskResult.value?.supervisor || [];
  const working = !!info?.running;
  const busy = saving || quickBusy || working;
  const watching = recipient === "watch";
  const displayRepo = isNew ? repo : task?.repo_path || quick?.repo_path || "";
  const displayMaterials = isNew ? materials : task?.external_files || quick?.external_files || [];
  const matchingJob = job && (taskId ? job.task_id === taskId : !job.task_id &&
    (quickId ? job.run_id === quickId : selection?.kind === "starting"));
  const lastRun = runs.at(-1);
  const latestWatch = supervisors.at(-1);
  const showWatch = latestWatch && (watching || !lastRun || latestWatch.id > lastRun.id);
  const pastWatch = showWatch ? supervisors.slice(0, -1) : supervisors;
  const activeTask = task && ["active", "budget_limited", "completed", "blocked","paused","waiting"].includes(task.status);
  const needsFeedback = task && ["completed", "blocked"].includes(task.status) &&
    !["running", "interrupted", "failed", "paused"].includes(lastRun?.status);
  const scope = taskId ? "task_id=" + taskId : quickId ? "run_id=" + quickId : null;
  const repoChoices = [...new Set([...home.tasks, ...home.quick].map(item => item.repo_path))].slice(0, 6);
  const canContinue = activeTask && !saving && (watching
    ? !!prompt.trim() && asking !== taskId && !info.supervising && info.used < info.budget
    : !info.stopping && (working || awaiting ? !!prompt.trim() : !quickBusy &&
      task.model_calls_used < task.max_model_calls && (!!prompt.trim() || !needsFeedback || !!info.queued)));

  useEffect(() => localStorage.setItem("repocoder.selection", JSON.stringify(selection)), [selection]);
  useEffect(() => setShowTaskTools(false), [taskId]);
  useEffect(() => {
    if (!showTaskTools) return;
    const closeOnEscape = event => { if (event.key === "Escape") setShowTaskTools(false); };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [showTaskTools]);
  useEffect(() => {
    if (selection?.kind === "starting" && job?.task_id == null && job?.run_id) {
      setSelection({kind: "quick", id: job.run_id});
    }
  }, [selection, job]);
  useEffect(() => { mid.current?.scrollTo({top: mid.current.scrollHeight}); }, [taskId, quickId, lastRun?.id, supervisors.at(-1)?.id, supervisors.at(-1)?.status, info?.events[0]?.id, info?.messages[0]?.id]);

  // Only follow a goal created by the message just submitted from this screen.
  useEffect(() => {
    if (!submitted || submitted.taskId !== taskId || !lastRun || lastRun.id <= submitted.after) return;
    if (lastRun.next_task_id) {
      setSubmitted(null);
      setSelection({kind: "task", id: lastRun.next_task_id});
      setWatchBudget(""); setTurnBudget(""); setBudget("");
    } else if (lastRun.status !== "running") setSubmitted(null);
  }, [submitted, taskId, lastRun?.id, lastRun?.status, lastRun?.next_task_id]);

  function select(next) {
    setSubmitted(null); setRecipient("exec"); setWatchBudget(""); setTurnBudget(""); setSelection(next); setShowSidebar(false); setShowTaskTools(false); setPrompt(""); setBudget(""); setError("");
  }
  function newTask() {
    if (displayRepo) setRepo(displayRepo);
    setMaterials([]); setCriteria(""); select(null);
  }
  async function act(work) {
    setSaving(true); setError("");
    try { return await work(); }
    catch (err) { setError(err.message); }
    finally { setSaving(false); setVersion(value => value + 1); }
  }
  function submit(event) {
    event.preventDefault();
    if (quick) {
      if (busy || !prompt.trim() || awaiting) return;
      act(async()=>{
        const started = await api("start",{kind:"task",thread_id:quick.thread_id,repo_path:quick.repo_path,prompt});
        select(started.task_id ? {kind:"task",id:started.task_id} : {kind:"starting"});
      });
      return;
    }
    if (!isNew && !canContinue) return;
    if (isNew && (!repo || !prompt.trim() || busy)) return;
    if (taskId && watching) {
      setAsking(taskId); setError(""); setPrompt("");
      api("tasks/" + taskId + "/supervisor", {instruction:prompt})
        .catch(err => setError("任务 #" + taskId + " · " + err.message))
        .finally(() => { setAsking(value => value === taskId ? null : value); setVersion(v => v + 1); });
      return;
    }
    act(async () => {
      if (isNew) {
        const started = await api("start", {kind:"task", repo_path: repo, prompt,
          budget: Number(budget || home.default_budget), criteria: criteria.split("\n").map(s => s.trim()).filter(Boolean), materials});
        select(started.task_id ? {kind: "task", id: started.task_id} : {kind: "starting"});
      } else {
        const started = await api("tasks/" + taskId + "/continue", {
          instruction: prompt, mode: "execute",
          expected_turn_id: working && lastRun?.status === "running" ? lastRun.turn_id : null
        });
        if (started.task_id && started.task_id !== taskId) select({kind:"task", id:started.task_id});
        else {
          if (prompt.trim() && started.status !== "queued") setSubmitted({taskId, after: lastRun?.id || 0});
          setPrompt("");
        }
      }
    });
  }
  function choose(material) {
    if (picker === "repo") setRepo(material.path);
    else if (isNew) setMaterials(previous => [...previous.filter(item => item.path !== material.path), material]);
    else act(() => api("tasks/" + taskId + "/materials", material));
    setPicker(null);
  }
  const approve = (id, approved) => act(() => api("runs/" + id + "/approval", {approved}));
  const pauseTask = () => {
    if (info.jobs.some(j => !j.finished && j.role !== "supervisor") &&
        !window.confirm("暂停会停止正在运行的作业，未保存的进度可能丢失。确认暂停？")) return;
    act(async () => {
      await api("tasks/" + taskId + "/stop", {});
      setRecipient("exec");
    });
  };
  const updateBudget = e => {
    e.preventDefault();
    act(async () => {
      await api("tasks/" + taskId + "/budget", {budget: Number(budget)});
      setBudget("");
    });
  };

  return <div className="layout">
    <Sidebar home={home} selection={selection} select={select} onNew={newTask} visible={showSidebar}/>
    <main className="center">
      <header className="topbar">
        <button className="icon show-menu" onClick={() => setShowSidebar(!showSidebar)} aria-label="任务列表"><Menu size={20}/></button>
        <div className="top-title"><span>{task ? "会话 #"+task.thread_id+" · 目标 #" + task.id : quick ? "快速问答" : "任务工作台"}</span>
          <h1>{task?.objective || quick?.question || (isNew ? "新建会话" : "正在打开任务")}</h1></div>
        {task && <Status value={awaiting ? "awaiting_approval" : working ? "running" : lastRun?.status === "running" ? "interrupted" : ["failed","paused"].includes(lastRun?.status) ? lastRun.status : task.status}/>}
        {task && <button className="button task-tools-open" type="button" aria-label="任务工具晋升" onClick={() => setShowTaskTools(true)}><Settings2 size={15}/><span>工具晋升</span></button>}
        {task && working && !info?.legacy && <button className="button task-stop" type="button"
          disabled={info?.stopping || saving} title="停止本轮执行和当前作业，保留已保存的进度" onClick={pauseTask}>{info?.stopping ? "暂停中…" : "暂停"}</button>}
        <button className="icon show-panel" onClick={() => setShowWorkspace(!showWorkspace)} aria-label="工作区"><PanelRight size={19}/></button>
      </header>
      <div className={"conversation" + (isNew ? " welcome-area" : "")} ref={mid}>
        {(error || (!isNew && (taskResult.error || quickResult.error)) || homeResult.error) &&
          <p className="error" role="alert">{error || taskResult.error || quickResult.error || homeResult.error}</p>}
        {isNew ? <div className="welcome">
          <span className="hero-mark"><Code2 size={33} strokeWidth={1.6}/></span>
          <h2>准备好开始了</h2><p>选择一个仓库，然后告诉 RepoCoder 你想完成什么。</p>
          <button className="button repo-select" onClick={() => setPicker("repo")}><FolderOpen size={19}/>
            <span>{repo ? basename(repo) : "选择主仓库"}</span><ChevronRight size={16}/></button>
          {repoChoices.length > 0 && <div className="recent"><span>最近仓库</span>
            <div>{repoChoices.map(path => <button key={path} onClick={() => setRepo(path)} title={path}><Folder size={14}/>{basename(path)}</button>)}</div></div>}
        </div> : <div className="conversation-content">
          {task && thread.value && (thread.value.tasks.length>1 || thread.value.turns.some(t=>t.task_id==null)) && <details className="monitor">
            <summary>本会话的 {thread.value.tasks.length} 个目标和近期对话</summary>
            {thread.value.tasks.map(g => <p key={g.id}><button className="button" disabled={g.id===task.id}
              onClick={()=>select({kind:"task",id:g.id})}>目标 #{g.id} · {statusText[g.status]}</button> {g.objective.slice(0,120)}</p>)}
            {thread.value.turns.filter(t=>t.task_id!==task.id).map(t=><details key={t.id}>
              <summary>{t.task_id ? "目标 #"+t.task_id : "快速问答"} · {t.question.slice(0,80)}</summary><p>{t.answer || statusText[t.status]}</p></details>)}
          </details>}
          {quick && thread.value?.turns.filter(t=>t.id<quick.id).map(t=><article className="run" key={t.id}>
            <div className="user-message"><div>{t.question}</div></div>
            <div className="markdown"><ReactMarkdown>{t.answer || statusText[t.status]}</ReactMarkdown></div>
          </article>)}
          <Plan progress={progress} task={task}/>
          {runs.map((run, i) => <RunEntry key={run.id} run={run} latest={i === runs.length - 1} version={version}
            busy={busy} approve={approve} pendingTools={i === runs.length - 1 ? progress?.pending_tools : []}
            interrupted={run.status === "running" && !working && !(matchingJob && job.run_id === run.id && job.status === "running")}/>)}
          {matchingJob && job.status === "running" && !runs.some(run => run.id === job.run_id) &&
            <p className="working"><LoaderCircle size={16}/> 正在启动任务</p>}
          {matchingJob && job.error && !runs.some(run => run.error === job.error) &&
            <p className="error" role="alert">{job.error}</p>}
          {task && !runs.length && !matchingJob && <p className="muted">{working ? "正在启动执行 Agent…" : "任务尚未运行。"}</p>}
          {info?.model_timeout && !info.stopping &&
            <p className="muted">模型请求超时，正在等待已提交的作业结束。仍可暂停或延时。</p>}
          {info && <Monitor info={info} taskId={taskId} act={act} waiting={awaiting}/>}
          {pastWatch.length > 0 && <details className="monitor"><summary>历史监管对话</summary>
            {pastWatch.map(s => <p key={s.id}><b>{s.question}</b><br/>{s.answer || s.error || "未完成"}</p>)}</details>}
          {showWatch && <section className="monitor">
            <b>监管 Agent · {latestWatch.question}</b>
            <ReactMarkdown>{latestWatch.answer || latestWatch.error || (info.supervising ? "正在查看进度…" : "监管问答已中断")}</ReactMarkdown>
          </section>}
        </div>}
      </div>
      {quick && !awaiting && <div className="composer-wrap">
        <form className="composer" onSubmit={submit}>
          <textarea value={prompt} aria-label="继续会话" placeholder="继续对话…" onChange={e=>setPrompt(e.target.value)}/>
          <div className="composer-actions"><button className="primary send" disabled={busy || !prompt.trim()}>发送<ArrowRight size={17}/></button></div>
        </form></div>}
      {(isNew || task) && <div className="composer-wrap">
        {(isNew || activeTask) && <details className="advanced">
          <summary><Settings2 size={14}/>{isNew ? "高级设置" : "任务预算"}
            {task && <span>执行 {task.model_calls_used} / {task.max_model_calls} · 监管 {info.used} / {info.budget}</span>}</summary>
          {isNew ? <div className="advanced-inner"><label>模型调用预算<input type="number" min="3" value={budget} onChange={e => setBudget(e.target.value)} placeholder={String(home.default_budget)}/></label>
            <label>验收要求<textarea value={criteria} onChange={e => setCriteria(e.target.value)} placeholder="每行一条，可留空"/></label></div>
            : <><form className="budget" onSubmit={updateBudget}><input type="number" value={budget} onChange={e => setBudget(e.target.value)}
              min={task.max_model_calls + 1} required placeholder="新的总预算" aria-label="新的总预算"/>
            <button className="button" disabled={saving}>提高执行预算</button></form>
            <form className="budget" onSubmit={e=>{
              e.preventDefault();
              act(async()=>{await api("tasks/"+taskId+"/turn-budget",{budget:turnBudget ? Number(turnBudget) : null}); setTurnBudget("");});
            }}><input aria-label="单轮调用上限" type="number" min="3" value={turnBudget} onChange={e=>setTurnBudget(e.target.value)}
              placeholder={task.turn_budget ? "当前 "+task.turn_budget+" 次" : "默认上限"}/>
              <button className="button" disabled={saving}>{turnBudget ? "设置后续单轮预算" : "恢复单轮默认值"}</button></form>
            <form className="budget" onSubmit={e => {
              e.preventDefault();
              act(async () => {await api("tasks/" + taskId + "/supervisor-budget", {budget:Number(watchBudget)}); setWatchBudget("");});
            }}><input type="number" min={info.budget + 1} required value={watchBudget} onChange={e => setWatchBudget(e.target.value)} placeholder="监管总预算"/>
            <button className="button" disabled={saving}>提高监管预算</button></form></>}
        </details>}
        <form className="composer" onSubmit={submit}>
          <textarea aria-label={isNew ? "任务指令" : "补充指令"} value={prompt}
            disabled={saving || (!isNew && !activeTask)} onChange={e => setPrompt(e.target.value)}
            placeholder={isNew ? "想问什么，或者希望我做什么？" : watching
              ? (info.used >= info.budget ? "监管预算已用尽，可在任务预算中提高额度" : "向监管 Agent 询问进度…")
              : info.stopping ? "正在暂停，可先输入消息…" : working || awaiting
              ? "发给执行 Agent，消息会排队…" : task && task.model_calls_used >= task.max_model_calls
              ? "执行预算已用尽，可在任务预算中提高额度" : "问个问题，或告诉我下一步想做什么…"}
            onKeyDown={e => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") e.currentTarget.form.requestSubmit(); }}/>
          <div className="composer-actions">
            <button className="icon" type="button" aria-label="添加文件资料" disabled={!isNew && (!activeTask || busy || awaiting)} onClick={() => setPicker("file")}><Paperclip size={19}/></button>
            <button className="icon" type="button" aria-label="添加可用文件夹" disabled={!isNew && (!activeTask || busy || awaiting)} onClick={() => setPicker("directory")}><FolderOpen size={19}/></button>
            {isNew && materials.length > 0 && <span>{materials.length} 项资料</span>}
            {info && <div className="kind" role="group" aria-label="接收消息的 Agent">
              <button type="button" aria-pressed={!watching} className={!watching ? "active" : ""}
                onClick={() => setRecipient("exec")}>执行</button>
              <button type="button" aria-pressed={watching} className={watching ? "active" : ""}
                onClick={() => setRecipient("watch")}>监管</button>
            </div>}
            {info?.queued > 0 && <span className="agent-note">{info.queued} 条排队</span>}
            <button className="primary send" disabled={isNew ? busy || !repo || !prompt.trim() : !canContinue}>
              {saving ? "处理中" : isNew ? "发送" : watching ? (asking === taskId || info.supervising ? "回答中" : "询问")
                : working || awaiting ? "排队" : prompt.trim() ? "发送" : "继续"}<ArrowRight size={17}/></button>
          </div>
        </form>
      </div>}
    </main>
    <Workspace repo={displayRepo} taskId={taskId} busy={busy} materials={displayMaterials} openPicker={setPicker}
      removeDraft={isNew ? path => setMaterials(previous => previous.filter(item => item.path !== path)) : null}
      editable={isNew || (activeTask && !busy && !awaiting)} scope={scope} version={version + String(job?.status)}
      visible={showWorkspace} close={() => setShowWorkspace(false)}/>
    {task && showTaskTools && <div className="overlay" onMouseDown={event => {
      if (event.target === event.currentTarget) setShowTaskTools(false);
    }}>
      <section className="dialog task-tool-dialog" role="dialog" aria-modal="true" aria-labelledby="task-tools-title">
        <header><Settings2 size={17}/><h2 id="task-tools-title">任务工具晋升</h2>
          <button className="icon end" type="button" aria-label="关闭工具晋升" onClick={() => setShowTaskTools(false)}><X size={18}/></button>
        </header>
        <div className="task-tool-body"><TaskTools key={task.id} taskId={task.id} busy={busy}
          version={version + String(job?.status)} onPromote={act}/></div>
      </section>
    </div>}
    {picker && <Picker purpose={picker} initial={displayRepo ? displayRepo.replace(/[\\/][^\\/]+$/, "") : ""}
      onClose={() => setPicker(null)} onChoose={choose}/>}
  </div>;
}

createRoot(document.getElementById("root")).render(<App/>);
