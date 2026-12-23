import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from langchain.messages import AIMessage
from app.agent.context import WorkspaceContext
from app.agent.workflow import review
from app.computer.readback import compare_lines


def trace():
    rows = []
    for hwnd in (101,202,303):
        frame = str(hwnd)
        for tool,args,data in [
            ("observe",{},dict(hwnd=hwnd,frame=frame,controls=[dict(role="Text",name="before")])),
            ("act",dict(frame=frame,clicks=["go"]),dict(executed=1)),
            ("observe",{},dict(hwnd=hwnd,frame=frame+"x",ocr=[dict(text="done")]))]:
            rows.append(dict(tool_call_id=f"call_{len(rows)}",tool_name="mcp_desktop_"+tool,
                             arguments=args,result=json.dumps(data),status="success"))
    return rows


def verdict(ids):
    return review.ReviewResult(decision="completed",checks=[
        review.CriterionCheck(criterion=f"C{i}",passed=True,evidence_ids=[eid],reason="ok")
        for i,eid in enumerate(ids,1)])


class TestStageReview(TestCase):
    def check_review(self,records,results,**changes):
        state = dict(messages=[AIMessage(content="done")],model_calls=0,
                     plan=[{"status":"completed"}],acceptance_criteria=["source","middle","output"])
        state.update(changes)
        runtime = SimpleNamespace(context=WorkspaceContext(root=Path(".")))
        with patch.object(review,"extract_tool_calls",return_value=records),patch.object(
                review,"invoke",side_effect=results) as mock:
            result = review.review_task(state,runtime)
        return result,mock.call_count

    def test_pair_and_retry(self):
        r,c = self.check_review(trace(),[verdict([]),verdict(["E2","E5","E8"])])
        self.assertEqual((c,r["model_calls"],r["decision"]),(2,2,"completed"))
        self.assertEqual(r["verification"][0]["evidence_ids"],["call_1","call_2"])

    def test_unchanged(self):
        r,c = self.check_review(trace(),[verdict([]),verdict([])])
        self.assertEqual((c,r["decision"]),(2,"waiting"))
        r,c = self.check_review(trace(),[],verification=r["verification"],review_digest=r["review_digest"])
        self.assertEqual(c,0)

    def test_stale_frame_after_source_readback(self):
        rows = trace()
        failed = dict(rows[1],status="error",tool_call_id="bad",arguments={"frame":"unknown"},
                      result="Error calling tool 'act': 旧观察编号失效，请重新观察")
        rows.insert(4,failed)
        r,_ = self.check_review(rows,[verdict(["E2","E6","E9"])])
        self.assertEqual(r["decision"],"completed")
        failed["result"]="完整执行 1 步，已发出的输入可能生效，旧观察编号失效，请重新观察"
        r,_ = self.check_review(rows,[verdict(["E2","E6","E9"])])
        self.assertNotEqual(r["decision"],"completed")

    def test_wrong_window(self):
        rows = trace()
        rows[-1]["result"] = json.dumps(dict(hwnd=101,ocr=[dict(text="done")]))
        r,_ = self.check_review(rows,[verdict(["E2","E5","E8"])])
        self.assertNotEqual(r["decision"],"completed")

    def test_final_missing(self):
        r,_ = self.check_review(trace(),[verdict(["E3","E6","E6"])])
        self.assertNotEqual(r["decision"],"completed")

    def test_cells(self):
        words = [dict(text="|A│23｜-56|",score=.97,center=[0,0])]
        self.assertEqual(compare_lines(words,["A","23","-56"])["matched"],[1,2,3])
        self.assertEqual(compare_lines(words,["3","56"])["matched"],[])
