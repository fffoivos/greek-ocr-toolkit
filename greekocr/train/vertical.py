"""Optional run-input recipe changes for native tall crops. No H48 rotation."""
import base64
import io
import json
from pathlib import Path

import numpy as np
from PIL import Image

DEV_POOLS = {'validation', 'harvest_dev', 'seal04_dev'}
TRAIN_POOLS = {'non_parliament', 'parliament'}
DROP_RULE = 'bbox h>w; otherwise H48 width=64, constant right padding, 0<content_width<48 and content_width<=18*label_codepoints'


def tall_reason(row, png, bbox=None):
    """Box takes precedence, including a known horizontal or square box.

    The fallback uses exact importer padding, not an ink threshold: a faint
    pixel counts as content. Width/label prevents a lone short glyph firing.
    It is a calibrated proxy for unboxed rows, not recovered native geometry.
    """
    box = row.get('bbox') if row.get('bbox') is not None else bbox
    if box is not None:
        x0, y0, x1, y1 = box
        if x1 <= x0 or y1 <= y0:
            raise ValueError('invalid native bbox')
        return 'bbox' if y1-y0 > x1-x0 else None
    if row['width'] != 64:
        return None
    with Image.open(io.BytesIO(png)) as im:
        arr = np.asarray(im)
    active = np.flatnonzero(np.any(arr != arr[0, -1], axis=0))
    width = int(active[-1]+1) if active.size else 0
    if 0 < width < 48 and width <= 18*len(row['label_ids']):
        return 'letterbox/label'
    return None


def training_boxes(path):
    if path is None:
        return {}
    import pyarrow.parquet as pq
    table = pq.read_table(path, columns=['line_id', 'bbox'], filters=[('split', '=', 'train')])
    return {r['line_id']: r['bbox'] for r in table.to_pylist() if r['bbox'] is not None}


def load_overlay(path):
    entries = json.loads(Path(path).read_text())
    for lid, entry in entries.items():
        if not lid or entry['pool'] not in DEV_POOLS:
            raise ValueError('overlay is restricted to pooled dev')
        if entry['action'] == 'replace':
            png = base64.b64decode(entry['png_base64'], validate=True)
            with Image.open(io.BytesIO(png)) as im:
                if im.mode != 'L' or im.height != 48 or not 64 <= im.width <= 2560:
                    raise ValueError('overlay PNG contract mismatch')
            entry['_png'] = png
        elif entry['action'] != 'exclude':
            raise ValueError('unknown overlay action')
    return entries
