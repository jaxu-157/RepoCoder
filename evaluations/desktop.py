"""Synthetic closed-loop performance probe or read-only per-run counters. No real input."""
import argparse
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch


def simulate(seconds=3):
    from PIL import Image, ImageDraw
    from app.computer.controller import Desktop
    from app.computer.tracking import Policy
    import cv2  # warm native imports before measuring
    del cv2

    x, speed = 48, 7
    keys, sent = set(), []
    paddle = 320
    def capture():
        nonlocal x, speed, paddle
        x += speed
        if x > 620 or x < 20:
            speed = -speed
        paddle += 8 * (int("right" in keys) - int("left" in keys))
        image = Image.new("RGB",(640,360))
        draw = ImageDraw.Draw(image)
        draw.rectangle((x-4,90,x+4,98),fill="red")
        draw.rectangle((paddle-16,336,paddle+16,342),fill="white")
        return image

    def keyboard(code, up=False):
        sent.append((code,up))
        (keys.discard if up else keys.add)(code)

    native = SimpleNamespace(
        physical_input=lambda:nullcontext(lambda:False), emergency=lambda:False,
        menus=lambda hwnd:[], foreground=lambda:1, identity=lambda hwnd:(1,"Simulation"), dpi=lambda hwnd:96,
        user=SimpleNamespace(SetThreadDpiAwarenessContext=lambda value:0),
        bounds=lambda hwnd:(0,0,640,360), source=lambda box:nullcontext(capture),
        keycode=lambda k:k, keyboard=keyboard)
    with patch("app.computer.controller.native",native), patch(
            "app.computer.controller.resource",return_value=nullcontext()):
        desk = Desktop()
        try:
            frame = desk.observe("geometry")["frame"]
            policy = Policy(mode="follow",target={"rgb":[255,0,0]},
                            reference={"rgb":[255,255,255]}, hold_ms=80, lead_ms=30)
            result = desk.react(frame, seconds=seconds, fps=30, policy=policy, dry_run=False)
            return dict(result, synthetic=True, mock_events=len(sent), held_at_exit=sorted(keys))
        finally:
            desk.close()


def report(run):
    from app.persistence.coordination import rows
    from app.persistence.local import store
    scope = "SELECT ? UNION SELECT r.id FROM runs r JOIN agents a ON r.agent_id=a.id WHERE a.parent_run_id=?"
    counts = rows(f"""SELECT purpose,count(*) calls,sum(duration_ms) model_ms,
        sum(input_tokens) input_tokens,sum(output_tokens) output_tokens,sum(cached_tokens) cached_tokens
        FROM model_calls WHERE run_id IN ({scope}) GROUP BY purpose""",run,run)
    tools = rows(f"""SELECT tool_name,status,count(*) calls FROM tool_calls
        WHERE run_id IN ({scope}) AND tool_name GLOB 'mcp_desktop_*' GROUP BY tool_name,status""",run,run)
    with store() as db:
        events = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_events'").fetchone():
            events = [json.loads(row[0]) for row in db.execute(
                """SELECT detail FROM desktop_events WHERE session IN (
                   SELECT session FROM desktop_events WHERE kind='run' AND json_extract(detail,'$.run_id')=?
                   )""",(run,))]
    ms = {k:round(sum(e.get(k,0) or 0 for e in events),2)
          for k in ("elapsed_ms","capture_ms","uia_ms","local_perception_ms","vision_ms","ms")}
    runs = rows("""SELECT status, round((julianday(finished_at)-julianday(created_at))*86400,1)
                   elapsed_seconds FROM runs WHERE id=?""",run)
    if not runs:
        raise ValueError(f"运行不存在: {run}")
    totals = rows(f"""SELECT count(*) tool_calls,
        count(CASE WHEN status='error' THEN 1 END) errors,
        count(CASE WHEN tool_name='read_artifact' THEN 1 END) artifact_reads
        FROM tool_calls WHERE run_id IN ({scope})""",run,run)[0]
    return dict(run=run, **runs[0], **totals, models=counts, desktop=tools, events=len(events),
                timings_ms=ms if events else None,
                uia_starts=sum(e.get("uia_starts",0) for e in events),
                cache_hits=sum(e.get("cache_hits",0) for e in events),
                note="elapsed_ms 为观察总耗时，内含采集、UIA 和视觉等，ms 为动作耗时。并行耗时不能直接相加。")


def compare(first, repeat):
    a,b = report(first),report(repeat)
    return {"first":a,"repeat":b,"repeat_minus_first":{
        k:b[k]-a[k] for k in ("elapsed_seconds","tool_calls","errors","artifact_reads")
        if a[k] is not None and b[k] is not None},
        "note":"需人工核对相同任务、实际界面结果和验收，运行状态不等于验收通过。"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--compare",nargs=2,type=int)
    parser.add_argument("--run",type=int)
    parser.add_argument("--seconds",type=float,default=3)
    args = parser.parse_args()
    print(json.dumps(compare(*args.compare) if args.compare else report(args.run) if args.run else simulate(args.seconds), indent=2,ensure_ascii=False))
