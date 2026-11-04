"""Versioned FlowDoc wire contract; no store, tool registration or browser imports."""
import json
import re
from pathlib import Path

PROTOCOL = json.loads((Path(__file__).parent / "protocols/visual-v1.json").read_text())
if PROTOCOL["version"] != 1:
    raise ValueError("Unsupported FlowDoc visual protocol version")


def reference_markdown(visual_id: str = "vis_example") -> str:
    """Only substitute a validated identifier, never arbitrary source text."""
    safe_id = visual_id if re.fullmatch(PROTOCOL["id_pattern"], visual_id) else "vis_example"
    return PROTOCOL["reference_template"].replace("{visual_id}", safe_id)


def visual_instruction(visual_id: str = "vis_example") -> str:
    return PROTOCOL["instruction"] + "\n" + reference_markdown(visual_id)
