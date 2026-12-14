import json
import runpy
import sys
from contextlib import redirect_stdout
from io import StringIO


def main() -> None:
    printed = StringIO()

    try:
        args = json.load(sys.stdin)
        with redirect_stdout(printed):
            namespace = runpy.run_path(sys.argv[1])
            result = namespace["run"](args)

        output = json.dumps({
            "ok": True,
            "result": result,
            "printed": printed.getvalue(),
        }, ensure_ascii=False)
    except Exception as error:
        output = json.dumps({
            "ok": False,
            "error": f"{type(error).__name__}: {error}",
            "printed": printed.getvalue(),
        }, ensure_ascii=False)

    print(output)


if __name__ == "__main__":
    main()