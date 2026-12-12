"""Shared board selection for single-board report/advisor engines.

Selects one PCB from a ``.eprj3`` project (or a lone ``.epcb2``) and
pairs it with *its own* schematic sheet.  In a multi-board project an
unpaired board gets ``schematic=None`` (PCB attributes only) instead of
the merged schematic: designators repeat across boards, so merged-sheet
attributes would silently attribute another board's parts to this one
(the P0-5 lesson from the onsite pairing work).  The pairing status is
returned so callers can label the evidence honestly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from layout_polish.onsite.identify import pair_schematic
from layout_polish.parser.eprj3_loader import PcbModel, load_eprj3_project, load_pcb_file
from layout_polish.parser.esch2_loader import SchematicModel


@dataclass
class BoardSelection:
    project_name: str
    pcb: PcbModel
    schematic: SchematicModel | None
    # Schematic files whose DEVICE attributes may be merged (paired sheet
    # only; empty when unpaired so no cross-board attributes leak in).
    sch_files: list[Path] = field(default_factory=list)
    default_dir: Path = Path(".")
    pcb_count: int = 1
    selected_pcb_index: int = 0
    # "paired" | "single-board" | "unpaired-pcb-attrs-only" | "no-schematic"
    schematic_pairing: str = "no-schematic"


def select_board(
    target: str | Path,
    *,
    pcb_index: int | None = None,
    pcb_title: str | None = None,
) -> BoardSelection:
    """Resolve ``target`` to one board plus its paired schematic sheet."""
    path = Path(target)
    if path.is_file() and path.name.lower().endswith((".epcb2", ".epcb2.bak")):
        return BoardSelection(
            project_name=path.stem,
            pcb=load_pcb_file(path),
            schematic=None,
            default_dir=path.parent,
            schematic_pairing="no-schematic",
        )

    proj = load_eprj3_project(path)
    if not proj.pcbs:
        raise FileNotFoundError(f"工程 {target} 中未找到 PCB 文件")

    sel_idx = 0
    if pcb_index is not None:
        if pcb_index < 0 or pcb_index >= len(proj.pcbs):
            raise ValueError(f"pcb_index 超出范围：{pcb_index}")
        sel_idx = pcb_index
    elif pcb_title and pcb_title.strip():
        needle = pcb_title.strip().lower()
        found = next(
            (
                i
                for i, p in enumerate(proj.pcbs)
                if needle in {p.title.strip().lower(), p.pcb_path.stem.lower()}
            ),
            None,
        )
        if found is None:
            raise ValueError(f"未找到匹配的 PCB 板卡：{pcb_title}")
        sel_idx = found

    pcb = proj.pcbs[sel_idx]
    sheet, _why = pair_schematic(pcb, list(proj.schematics or []))
    if sheet is not None:
        return BoardSelection(
            project_name=proj.name,
            pcb=pcb,
            schematic=sheet,
            sch_files=[sheet.sch_path],
            default_dir=proj.root_dir,
            pcb_count=len(proj.pcbs),
            selected_pcb_index=sel_idx,
            schematic_pairing="paired",
        )
    if len(proj.pcbs) <= 1 and proj.schematic is not None:
        return BoardSelection(
            project_name=proj.name,
            pcb=pcb,
            schematic=proj.schematic,
            sch_files=list(proj.sch_files),
            default_dir=proj.root_dir,
            pcb_count=len(proj.pcbs),
            selected_pcb_index=sel_idx,
            schematic_pairing="single-board",
        )
    return BoardSelection(
        project_name=proj.name,
        pcb=pcb,
        schematic=None,
        sch_files=[],
        default_dir=proj.root_dir,
        pcb_count=len(proj.pcbs),
        selected_pcb_index=sel_idx,
        schematic_pairing="unpaired-pcb-attrs-only" if proj.schematics else "no-schematic",
    )
