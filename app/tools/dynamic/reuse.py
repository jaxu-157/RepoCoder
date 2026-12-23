"""Distill a narrow, deterministic transform. Never copy arbitrary generated code or examples."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from . import promotion, store

FUNCTIONS = {"abs","len","min","max","sum","sorted","round","str","int","float","bool"}
METHODS = {"strip","lstrip","rstrip","lower","upper","casefold","title","splitlines","split","join","replace"}
TYPES = {"number","integer","string","boolean","array"}
KEY = re.compile(r"[a-z][a-z_]{0,29}")
PRIVATE = re.compile("secret|passw|token|key|auth|cookie|path|url|email|phone|account|credential")


def transform(review):
    # Construct a new expression, stripping all original metadata and code other than the allowlisted grammar.
    schema = review["parameters"]
    props = schema["properties"]
    if not 1<=len(props)<=6 or set(schema.get("required",[]))!=set(props):
        return
    if any(not KEY.fullmatch(k) or PRIVATE.search(k) or v.get("type") not in TYPES for k,v in props.items()):
        return
    body = ast.parse(review["source"]).body
    if len(body)!=1:
        return
    fn = body[0]
    if (not isinstance(fn,ast.FunctionDef) or fn.decorator_list or fn.args.defaults
            or fn.returns or any(a.annotation for a in fn.args.args) or getattr(fn,"type_params",[])):
        return
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    if len(body)!=1:
        return
    stmt = body[0]
    if not isinstance(stmt,ast.Return):
        return
    expr = stmt.value
    if expr is None or len(list(ast.walk(expr)))>48:
        return
    seen = set()

    def valid(x):
        if isinstance(x,ast.Subscript):
            if (isinstance(x.value,ast.Name) and x.value.id=="args" and isinstance(x.slice,ast.Constant)
                    and x.slice.value in props):
                seen.add(x.slice.value)
                return True
        if isinstance(x,ast.Call) and not x.keywords and all(valid(arg) for arg in x.args):
            return ((isinstance(x.func,ast.Name) and x.func.id in FUNCTIONS)
                    or (isinstance(x.func,ast.Attribute) and x.func.attr in METHODS and valid(x.func.value)))
        if isinstance(x,ast.BinOp) and isinstance(x.op,(ast.Add,ast.Sub,ast.Div,ast.Mult)):
            return valid(x.left) and valid(x.right)
        return isinstance(x,ast.Constant) and x.value in (""," ",",",";","|","\n","\t","-",0,1,2,10,100)

    if not valid(expr) or seen!=set(props):
        return
    expression = ast.unparse(expr)
    params = {"type":"object","properties":{k:{"type":v["type"]} for k,v in props.items()},
              "required":sorted(props),"additionalProperties":False}
    code = f"def run(args):\n    return {expression}\n"
    digest = hashlib.sha256((code+json.dumps(params,sort_keys=True)).encode()).hexdigest()
    return {"name":"shared_transform_"+digest[:16], "parameters":params,
            "description":"纯数据转换 "+expression, "status":"active","automatic":True,
            "sha256":hashlib.sha256(code.encode()).hexdigest()},code


def publish(task_id,name):
    review = promotion.review_task_tool(task_id,name)
    result = transform(review)
    if not result:
        return
    manifest, code = result
    cases = review["tests"]
    if len(cases)>8 or any(c.get("files") for c in cases) or len(json.dumps(cases))>8192:
        return
    root = promotion.SHARED_ROOT
    target = root/manifest["name"]
    if target.exists():
        return
    root.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix=".auto-",dir=root) as tmp:
        package = Path(tmp)/manifest["name"]
        package.mkdir()
        source = package/"tool.py"
        source.write_text(code,encoding="utf8",newline="")
        # A single AppContainer startup, even if several independent fixtures were supplied.
        batch = package/"validate.py"
        batch.write_text(code.replace("def run(args):","def convert(args):",1)
                         +"\ndef run(args):\n    return [convert(row) for row in args['rows']]\n",
                         encoding="utf8")
        with TemporaryDirectory(prefix="RepoCoderTransform-") as work:
            actual = store.run_tool_in_subprocess(batch,{"rows":[c["args"] for c in cases]},
                                                  cwd=Path(work),permission_mode="ask",timeout=15)
        if actual != [case["expected"] for case in cases]:
            return
        batch.unlink()
        (package/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False),encoding="utf8")
        package.rename(target)
    return manifest["name"]


def learn(task_id,records):
    if os.getenv("REPOCODER_AUTO_SHARE","1")!="1":
        return
    used = {r["tool_name"] for r in records if r["status"]=="success"
            and r.get("source","executed")=="executed"}
    for spec in store.load_active_tool_specs(task_id):
        if spec["name"] in used:
            try:
                publish(task_id,spec["name"])
            except (ValueError,RuntimeError,OSError,TypeError,SyntaxError,KeyError,AttributeError):
                continue
