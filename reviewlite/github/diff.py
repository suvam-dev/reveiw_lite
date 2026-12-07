import re

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def added_lines(patch: str) -> dict[int, str]:
    """Return added lines only when every hunk is complete."""
    anchors = {}
    old_left = new_left = 0
    in_hunk = False
    for row in patch.split("\n"):
        if match := HUNK.match(row):
            if old_left or new_left:
                return {}
            old_left = int(match[2]) if match[2] is not None else 1
            new_left = int(match[4]) if match[4] is not None else 1
            line = int(match[3])
            in_hunk = True
        elif (
            row == "\\ No newline at end of file"
            or not in_hunk
            and row.startswith(("--- ", "+++ ", "diff "))
        ):
            continue
        elif row.startswith("+") and new_left:
            if line in anchors:
                return {}
            anchors[line] = row[1:]
            new_left -= 1
            line += 1
        elif row.startswith("-") and old_left:
            old_left -= 1
        elif row.startswith(" ") and old_left and new_left:
            old_left -= 1
            new_left -= 1
            line += 1
        elif row:
            return {}
    return {} if old_left or new_left else anchors
