#!/usr/bin/env python3
"""Regenerate web/models/*.glb from app/glb_models.py (original models)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.glb_models import MODELS, OUT, write_glb

if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, fn in MODELS.items():
        size, tris, _ = write_glb(fn(), OUT / f"{name}.glb", name)
        print(f"{name}.glb {size} bytes {tris} tris")
