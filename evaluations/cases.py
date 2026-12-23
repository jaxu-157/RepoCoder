"""Small synthetic repositories. Only files and issue are staged for the agent."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    name: str
    issue: str
    files: dict[str, str]
    editable: tuple[str, ...]
    hidden: str


CASES = (
    Case(
        "invoice-replay",
        "修复订单报表。支付回调可能重复，只有成功支付的记录才计入，按交易 id 去重，"
        "同一 id 取首次成功的金额，保留不同 id 的同额交易。不能修改输入和对外接口。",
        {
            "report.py": """from payments import settled

def total(rows):
    return sum(row['cents'] for row in settled(rows))
""",
            "payments.py": """def settled(rows):
    for row in rows:
        if row['status'] == 'paid':
            yield row
""",
            "test_public.py": """import unittest
from report import total

class Billing(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(total([]), 0)
    def test_replay(self):
        row = dict(id='a', cents=100, status='paid')
        self.assertEqual(total([row, row.copy()]), 100)
""",
        },
        ("report.py", "payments.py"),
        """import unittest
from report import total

def event(key, amount, status='paid'):
    return dict(id=key, cents=amount, status=status)

class Extra(unittest.TestCase):
    def test_pending_first(self):
        self.assertEqual(total([event('x',99,'pending'), event('x',43)]),43)
    def test_conflicting_replay(self):
        self.assertEqual(total([event('z',0),event('a',7),event('z',9)]),7)
    def test_equal_values(self):
        self.assertEqual(total([event(1,20),event(2,20),event(3,19,'failed')]),40)
    def test_reentrant(self):
        data=[event('a',7),event('a',7)]
        self.assertEqual([total(data),total(data),data],[7,7,[event('a',7),event('a',7)]])
""",
    ),
    Case(
        "pagination",
        "实现分页参数贯通。分页函数 page 和服务接口 list_items 都要接受可选参数 offset（默认 0），"
        "按原顺序跳过 offset 项再取 limit 项，负 offset 抛 ValueError，保留原有位置参数和默认值。",
        {
            "paging.py": """def page(items, limit=2):
    return items[:limit]
""",
            "service.py": """from paging import page

def list_items(items, limit=2):
    return {'items': page(items, limit), 'total': len(items)}
""",
            "test_public.py": """import unittest
from service import list_items

class Public(unittest.TestCase):
    def test_default(self):
        self.assertEqual(list_items([1,2,3]), {'items':[1,2], 'total':3})
    def test_offset(self):
        self.assertEqual(list_items([1,2,3,4],offset=1), {'items':[2,3], 'total':4})
""",
        },
        ("paging.py", "service.py"),
        """import unittest
from paging import page
from service import list_items

class Extra(unittest.TestCase):
    def test_helper(self):
        self.assertEqual(page([4,1,2],1,offset=1),[1])
    def test_negative(self):
        for f in (page,list_items):
            with self.assertRaises(ValueError):
                f([1,2],offset=-1)
    def test_boundaries(self):
        self.assertEqual(list_items([1,2],3,offset=2),{'items':[], 'total':2})
        self.assertEqual(list_items([1,2],0,offset=1)['items'],[])
    def test_legacy(self):
        self.assertEqual(list_items(['b','a','x'],1),{'items':['b'], 'total':3})
        self.assertEqual(page([4,2,1]),[4,2])
""",
    ),
)
