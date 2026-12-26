#!/usr/bin/env python3
"""Build original low-poly GLB models for StockSaathi landing (own code, no
external assets). Run: python3 scripts/build_glb.py
Output: web/models/*.glb  (glTF 2.0 binary, PBR materials, no textures)
License: original work created for StockSaathi; free to use in this product.
"""
import io, json, math, struct
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "web" / "models"

# ---------- math helpers ----------
def rot_matrix(rx=0.0, ry=0.0, rz=0.0):
    cx, sx, cy, sy, cz, sz = (math.cos(rx), math.sin(rx), math.cos(ry),
                              math.sin(ry), math.cos(rz), math.sin(rz))
    # R = Rz * Ry * Rx
    return [
        [cz*cy, cz*sy*sx - sz*cx, cz*sy*cx + sz*sx],
        [sz*cy, sz*sy*sx + cz*cx, sz*sy*cx - cz*sx],
        [-sy,   cy*sx,            cy*cx],
    ]

def xform(p, m, t):
    return [m[0][0]*p[0]+m[0][1]*p[1]+m[0][2]*p[2]+t[0],
            m[1][0]*p[0]+m[1][1]*p[1]+m[1][2]*p[2]+t[1],
            m[2][0]*p[0]+m[2][1]*p[1]+m[2][2]*p[2]+t[2]]

def xdir(p, m):
    v = [m[0][0]*p[0]+m[0][1]*p[1]+m[0][2]*p[2],
         m[1][0]*p[0]+m[1][1]*p[1]+m[1][2]*p[2],
         m[2][0]*p[0]+m[2][1]*p[1]+m[2][2]*p[2]]
    n = math.sqrt(sum(c*c for c in v)) or 1.0
    return [c/n for c in v]

class Model:
    """Collects transformed primitives grouped by material."""
    def __init__(self):
        self.parts = {}  # material -> (positions, normals, indices)

    def _add(self, mat, verts, norms, tris, m, t):
        pos, nor, idx = self.parts.setdefault(mat, ([], [], []))
        base = len(pos)
        for v in verts:
            pos.append(xform(v, m, t))
        for n in norms:
            nor.append(xdir(n, m))
        for tri in tris:
            idx.extend(base + i for i in tri)

    def box(self, mat, size, at=(0, 0, 0), rot=(0, 0, 0)):
        x, y, z = [s/2 for s in size]
        faces = [  # (normal, 4 corners CCW seen from outside)
            ((0, 0, 1),  [(-x, -y, z), (x, -y, z), (x, y, z), (-x, y, z)]),
            ((0, 0, -1), [(x, -y, -z), (-x, -y, -z), (-x, y, -z), (x, y, -z)]),
            ((1, 0, 0),  [(x, -y, z), (x, -y, -z), (x, y, -z), (x, y, z)]),
            ((-1, 0, 0), [(-x, -y, -z), (-x, -y, z), (-x, y, z), (-x, y, -z)]),
            ((0, 1, 0),  [(-x, y, z), (x, y, z), (x, y, -z), (-x, y, -z)]),
            ((0, -1, 0), [(-x, -y, -z), (x, -y, -z), (x, -y, z), (-x, -y, z)]),
        ]
        verts, norms, tris = [], [], []
        for n, corners in faces:
            b = len(verts)
            verts.extend(corners); norms.extend([n]*4)
            tris += [(b, b+1, b+2), (b, b+2, b+3)]
        self._add(mat, verts, norms, tris, rot_matrix(*rot), at)

    def cylinder(self, mat, r, h, at=(0, 0, 0), rot=(0, 0, 0), seg=20, r_top=None):
        rt = r if r_top is None else r_top
        verts, norms, tris = [], [], []
        for i in range(seg + 1):
            a = 2*math.pi*i/seg; c, s = math.cos(a), math.sin(a)
            verts += [(r*c, -h/2, r*s), (rt*c, h/2, rt*s)]
            norms += [(c, 0, s), (c, 0, s)]
        for i in range(seg):
            b = 2*i
            tris += [(b, b+2, b+3), (b, b+3, b+1)]
        for sign, rr, yy in ((1, rt, h/2), (-1, r, -h/2)):  # caps
            b = len(verts)
            verts.append((0, yy, 0)); norms.append((0, sign, 0))
            for i in range(seg + 1):
                a = 2*math.pi*i/seg
                verts.append((rr*math.cos(a), yy, rr*math.sin(a)))
                norms.append((0, sign, 0))
            for i in range(seg):
                tris.append((b, b+1+i, b+2+i) if sign > 0 else (b, b+2+i, b+1+i))
        self._add(mat, verts, norms, tris, rot_matrix(*rot), at)

    def sphere(self, mat, r, at=(0, 0, 0), scale=(1, 1, 1), seg=20, rings=14):
        verts, norms, tris = [], [], []
        for j in range(rings + 1):
            phi = math.pi*j/rings
            for i in range(seg + 1):
                th = 2*math.pi*i/seg
                d = (math.sin(phi)*math.cos(th), math.cos(phi), math.sin(phi)*math.sin(th))
                verts.append((r*scale[0]*d[0], r*scale[1]*d[1], r*scale[2]*d[2]))
                norms.append(d)
        for j in range(rings):
            for i in range(seg):
                a = j*(seg+1)+i; b = a+seg+1
                tris += [(a, b, b+1), (a, b+1, a+1)]
        self._add(mat, verts, norms, tris, rot_matrix(), at)

    def torus(self, mat, R, r, at=(0, 0, 0), rot=(0, 0, 0), seg=28, tube=12, arc=2*math.pi):
        verts, norms, tris = [], [], []
        steps = max(2, int(seg*arc/(2*math.pi)))
        for i in range(steps + 1):
            u = arc*i/steps
            for j in range(tube + 1):
                v = 2*math.pi*j/tube
                cx, cy = R*math.cos(u), R*math.sin(u)
                d = (math.cos(v)*math.cos(u), math.cos(v)*math.sin(u), math.sin(v))
                verts.append((cx + r*d[0], cy + r*d[1], r*d[2]))
                norms.append(d)
        for i in range(steps):
            for j in range(tube):
                a = i*(tube+1)+j; b = a+tube+1
                tris += [(a, b, b+1), (a, b+1, a+1)]
        self._add(mat, verts, norms, tris, rot_matrix(*rot), at)

    def prism(self, mat, points2d, depth, at=(0, 0, 0), rot=(0, 0, 0)):
        """Extrude a convex 2D polygon (CCW) along +Z, centred."""
        n = len(points2d); z = depth/2
        verts, norms, tris = [], [], []
        for zz, sgn in ((z, 1), (-z, -1)):  # front/back fans
            b = len(verts)
            cx = sum(p[0] for p in points2d)/n; cy = sum(p[1] for p in points2d)/n
            verts.append((cx, cy, zz)); norms.append((0, 0, sgn))
            for p in points2d:
                verts.append((p[0], p[1], zz)); norms.append((0, 0, sgn))
            for i in range(n):
                a, c = b+1+i, b+1+(i+1) % n
                tris.append((b, a, c) if sgn > 0 else (b, c, a))
        for i in range(n):  # sides
            p, q = points2d[i], points2d[(i+1) % n]
            ex, ey = q[0]-p[0], q[1]-p[1]
            ln = math.hypot(ex, ey) or 1
            nrm = (ey/ln, -ex/ln, 0)
            b = len(verts)
            verts += [(p[0], p[1], -z), (q[0], q[1], -z), (q[0], q[1], z), (p[0], p[1], z)]
            norms += [nrm]*4
            tris += [(b, b+1, b+2), (b, b+2, b+3)]
        self._add(mat, verts, norms, tris, rot_matrix(*rot), at)

# ---------- materials (sRGB -> linear approx via glTF baseColorFactor) ----------
def srgb(hexstr, alpha=1.0):
    vals = [int(hexstr[i:i+2], 16)/255 for i in (0, 2, 4)]
    lin = [v/12.92 if v <= 0.04045 else ((v+0.055)/1.055)**2.4 for v in vals]
    return lin + [alpha]

MATERIALS = {
    # name: (hex, metallic, roughness, alpha)
    "navy":    ("10283f", 0.25, 0.45, 1.0),
    "navy2":   ("1b3a57", 0.25, 0.5, 1.0),
    "teal":    ("2dd4bf", 0.1, 0.35, 1.0),
    "emerald": ("34d399", 0.1, 0.4, 1.0),
    "card":    ("c98d4b", 0.0, 0.85, 1.0),
    "card2":   ("a9743a", 0.0, 0.9, 1.0),
    "card3":   ("e0aa63", 0.0, 0.85, 1.0),
    "steel":   ("33526e", 0.6, 0.35, 1.0),
    "white":   ("eef4f6", 0.05, 0.5, 1.0),
    "amber":   ("f59e0b", 0.1, 0.45, 1.0),
    "red":     ("ef4444", 0.0, 0.4, 0.55),
    "dark":    ("0a1626", 0.3, 0.5, 1.0),
}

def write_glb(model, path, name):
    bin_parts, views, accessors, prims, mats = [], [], [], [], []
    offset = 0
    def add_buffer(data, target):
        nonlocal offset
        pad = (4 - len(data) % 4) % 4
        views.append({"buffer": 0, "byteOffset": offset,
                      "byteLength": len(data), "target": target})
        bin_parts.append(data + b"\x00"*pad)
        offset += len(data) + pad
        return len(views) - 1
    for mat_name, (pos, nor, idx) in sorted(model.parts.items()):
        hexcol, metal, rough, alpha = MATERIALS[mat_name]
        mat = {"name": mat_name, "pbrMetallicRoughness": {
            "baseColorFactor": srgb(hexcol, alpha),
            "metallicFactor": metal, "roughnessFactor": rough}}
        if alpha < 1:
            mat["alphaMode"] = "BLEND"
        mats.append(mat)
        pdata = b"".join(struct.pack("<3f", *p) for p in pos)
        ndata = b"".join(struct.pack("<3f", *n) for n in nor)
        use32 = len(pos) > 65535
        idata = b"".join(struct.pack("<I" if use32 else "<H", i) for i in idx)
        pv = add_buffer(pdata, 34962); nv = add_buffer(ndata, 34962)
        iv = add_buffer(idata, 34963)
        mins = [min(p[k] for p in pos) for k in range(3)]
        maxs = [max(p[k] for p in pos) for k in range(3)]
        accessors += [
            {"bufferView": pv, "componentType": 5126, "count": len(pos),
             "type": "VEC3", "min": mins, "max": maxs},
            {"bufferView": nv, "componentType": 5126, "count": len(nor), "type": "VEC3"},
            {"bufferView": iv, "componentType": 5125 if use32 else 5123,
             "count": len(idx), "type": "SCALAR"},
        ]
        a = len(accessors) - 3
        prims.append({"attributes": {"POSITION": a, "NORMAL": a+1},
                      "indices": a+2, "material": len(mats)-1})
    gltf = {
        "asset": {"version": "2.0",
                  "generator": "StockSaathi build_glb.py (original models)"},
        "scene": 0, "scenes": [{"nodes": [0], "name": name}],
        "nodes": [{"mesh": 0, "name": name}],
        "meshes": [{"name": name, "primitives": prims}],
        "materials": mats, "accessors": accessors, "bufferViews": views,
        "buffers": [{"byteLength": offset}],
    }
    js = json.dumps(gltf, separators=(",", ":")).encode()
    js += b" " * ((4 - len(js) % 4) % 4)
    binblob = b"".join(bin_parts)
    total = 12 + 8 + len(js) + 8 + len(binblob)
    blob = (struct.pack("<4sII", b"glTF", 2, total)
            + struct.pack("<I4s", len(js), b"JSON") + js
            + struct.pack("<I4s", len(binblob), b"BIN\x00") + binblob)
    if path is not None:
        Path(path).write_bytes(blob)
    tris = sum(len(v[2])//3 for v in model.parts.values())
    return total, tris, blob

# ---------- the six models ----------
def warehouse():
    m = Model()
    # shelf frame: 4 uprights, 3 levels of beams
    for sx in (-1.5, 1.5):
        for sz in (-0.45, 0.45):
            m.box("steel", (0.12, 2.6, 0.12), (sx, 1.3, sz))
    for lvl, y in enumerate((0.35, 1.25, 2.15)):
        m.box("navy2", (3.2, 0.1, 1.05), (0, y, 0))
        # boxes on this level
        rows = [(-1.05, "card", 0.8, 0.62), (-0.15, "teal", 0.72, 0.72),
                (0.72, "card3", 0.85, 0.55), (1.32, "navy", 0.45, 0.66)]
        if lvl == 1:
            rows = [(-1.15, "navy", 0.6, 0.7), (-0.35, "card3", 0.95, 0.58),
                    (0.55, "card", 0.7, 0.8), (1.25, "emerald", 0.5, 0.6)]
        if lvl == 2:
            rows = [(-0.95, "card3", 1.05, 0.6), (0.15, "card", 0.75, 0.78),
                    (0.95, "teal", 0.6, 0.62)]
        for x, mat, w, h in rows:
            m.box(mat, (w, h, 0.78), (x, y + 0.05 + h/2, 0))
            m.box("card2" if mat.startswith("card") else "dark",
                  (w*0.98, 0.05, 0.2), (x, y + 0.05 + h + 0.01, 0))  # tape strip
    # pallet + floor boxes in front
    for i in range(5):
        m.box("card2", (1.5, 0.07, 0.16), (-0.9, 0.1, -0.42 + i*0.21))
    m.box("card", (0.72, 0.55, 0.72), (-1.15, 0.42, 0.95))
    m.box("teal", (0.55, 0.45, 0.55), (-0.45, 0.37, 1.0))
    m.box("card3", (0.6, 0.5, 0.6), (1.15, 0.4, 0.9))
    # floating info cards (solid slabs, teal/emerald edge)
    for (x, y, z, mat) in ((-2.15, 2.5, 0.5, "teal"), (2.2, 1.55, 0.45, "emerald"),
                           (2.05, 2.85, 0.2, "amber")):
        m.box("white", (0.95, 0.58, 0.07), (x, y, z), rot=(0, -0.25 if x > 0 else 0.25, 0))
        m.box(mat, (0.95, 0.1, 0.08), (x, y + 0.24, z), rot=(0, -0.25 if x > 0 else 0.25, 0))
    return m

def analytics():
    m = Model()
    m.box("navy", (2.6, 1.7, 0.16), (0, 1.35, 0))                 # screen slab
    m.box("dark", (2.35, 1.45, 0.05), (0, 1.35, 0.1))             # screen face
    m.box("steel", (0.18, 0.55, 0.18), (0, 0.28, 0))              # stand
    m.box("navy2", (1.3, 0.1, 0.6), (0, 0.05, 0.05))              # base
    heights = (0.45, 0.75, 0.6, 1.0)
    for i, h in enumerate(heights):                                # bars
        m.box("teal" if i % 2 == 0 else "emerald",
              (0.3, h, 0.14), (-0.85 + i*0.45, 0.78 + h/2, 0.2))
    pts = [(-0.95, 1.35), (-0.5, 1.62), (-0.05, 1.48), (0.4, 1.9), (0.85, 1.72)]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):                   # trend line
        ln = math.hypot(x2-x1, y2-y1)
        m.box("amber", (ln, 0.06, 0.06), ((x1+x2)/2, (y1+y2)/2, 0.24),
              rot=(0, 0, math.atan2(y2-y1, x2-x1)))
    for x, y in pts:
        m.sphere("white", 0.055, (x, y, 0.24), seg=12, rings=8)
    m.torus("emerald", 0.34, 0.11, (1.55, 0.62, 0.35), rot=(0.5, -0.4, 0), arc=4.2)
    m.torus("navy2", 0.34, 0.11, (1.55, 0.62, 0.35), rot=(0.5, -0.4, 4.2), arc=2.08)
    m.box("white", (0.8, 0.5, 0.07), (-1.7, 2.05, 0.3), rot=(0, 0.3, 0))
    m.box("teal", (0.8, 0.09, 0.08), (-1.7, 2.26, 0.3), rot=(0, 0.3, 0))
    return m

def barcode():
    m = Model()
    m.box("card", (1.5, 1.15, 1.15), (-0.55, 0.62, 0))             # parcel
    m.box("card2", (1.52, 0.16, 0.3), (-0.55, 1.21, 0))           # tape
    m.box("white", (0.72, 0.52, 0.04), (-0.55, 0.66, 0.6))        # label
    widths = (0.05, 0.025, 0.07, 0.03, 0.05, 0.025, 0.08, 0.035, 0.05)
    x = -0.83
    for w in widths:                                               # barcode stripes
        m.box("dark", (w, 0.34, 0.02), (x + w/2, 0.66, 0.63))
        x += w + 0.028
    # scanner: head + handle, angled toward label
    m.box("navy", (0.62, 0.34, 0.42), (0.95, 1.15, 0.55), rot=(0, 0.5, -0.35))
    m.box("teal", (0.2, 0.2, 0.3), (0.72, 1.28, 0.72), rot=(0, 0.5, -0.35))
    m.box("navy2", (0.26, 0.85, 0.3), (1.18, 0.55, 0.42), rot=(0, 0.5, 0.28))
    m.box("dark", (0.3, 0.14, 0.34), (1.32, 0.16, 0.36), rot=(0, 0.5, 0.28))
    m.box("red", (0.85, 0.05, 0.05), (0.25, 0.95, 0.66), rot=(0, 0, 0.5))  # scan beam
    m.sphere("emerald", 0.09, (0.98, 1.42, 0.5), seg=12, rings=8)  # ok light
    return m

def expiry():
    m = Model()
    # crate: base + slats
    m.box("card2", (1.9, 0.12, 1.25), (0, 0.16, 0))
    for zz in (-0.58, 0.58):
        for yy in (0.38, 0.68, 0.98):
            m.box("card", (1.9, 0.18, 0.08), (0, yy, zz))
    for xx in (-0.92, 0.92):
        for yy in (0.38, 0.68, 0.98):
            m.box("card", (0.08, 0.18, 1.25), (xx, yy, 0))
        m.box("card2", (0.14, 1.05, 0.14), (xx, 0.62, 0.58))
        m.box("card2", (0.14, 1.05, 0.14), (xx, 0.62, -0.58))
    # jars / bottles inside
    for x, mat, h in ((-0.6, "emerald", 0.85), (-0.18, "teal", 1.0),
                      (0.26, "amber", 0.8), (0.66, "navy2", 0.92)):
        m.cylinder(mat, 0.17, h, (x, 0.22 + h/2, 0.12), seg=16)
        m.cylinder("white", 0.12, 0.12, (x, 0.28 + h, 0.12), seg=16)
    # clock badge
    m.torus("amber", 0.42, 0.09, (1.25, 1.55, 0.45), seg=28, tube=10)
    m.cylinder("white", 0.4, 0.06, (1.25, 1.55, 0.43), rot=(math.pi/2, 0, 0), seg=24)
    m.box("dark", (0.06, 0.3, 0.04), (1.25, 1.68, 0.5))
    m.box("dark", (0.24, 0.06, 0.04), (1.36, 1.5, 0.5), rot=(0, 0, -0.5))
    # warning triangle
    m.prism("amber", [(-0.34, -0.28), (0.34, -0.28), (0, 0.38)], 0.09,
            at=(-1.3, 1.5, 0.4), rot=(0, 0.3, 0))
    m.box("dark", (0.07, 0.3, 0.05), (-1.3, 1.48, 0.47), rot=(0, 0.3, 0))
    m.sphere("dark", 0.05, (-1.3, 1.28, 0.47), seg=10, rings=8)
    return m

def assistant():
    m = Model()
    m.cylinder("navy2", 0.85, 0.18, (0, 0.12, 0), seg=28)         # base disc
    m.cylinder("teal", 0.6, 0.08, (0, 0.25, 0), seg=28)
    m.sphere("steel", 0.72, (0, 1.25, 0), seg=28, rings=20)       # orb
    m.sphere("teal", 0.38, (0, 1.25, 0.52), scale=(1, 1, 0.55), seg=20, rings=14)
    m.sphere("white", 0.11, (-0.28, 1.62, 0.6), seg=12, rings=8)  # highlight eye
    m.torus("emerald", 1.02, 0.055, (0, 1.25, 0), rot=(1.15, 0, 0.35), seg=40, tube=10)
    m.torus("teal", 1.18, 0.04, (0, 1.25, 0), rot=(1.35, 0.4, -0.3), seg=40, tube=10)
    for a in (0.4, 2.5, 4.4):                                     # orbit dots
        m.sphere("amber", 0.09, (1.05*math.cos(a), 1.25 + 0.42*math.sin(a),
                                 0.55*math.sin(a)), seg=12, rings=8)
    # chat slab
    m.box("white", (1.05, 0.62, 0.08), (1.45, 2.05, 0.25), rot=(0, -0.35, 0))
    for i, w in enumerate((0.72, 0.5)):
        m.box("navy2", (w, 0.09, 0.04), (1.42, 2.18 - i*0.24, 0.31), rot=(0, -0.35, 0))
    m.box("teal", (0.34, 0.09, 0.04), (1.6, 1.7, 0.31), rot=(0, -0.35, 0))
    return m

def cloud():
    m = Model()
    for i in range(3):                                             # server stack
        y = 0.35 + i*0.52
        m.box("navy" if i % 2 == 0 else "navy2", (1.7, 0.44, 1.1), (-0.45, y, 0))
        m.box("dark", (1.5, 0.3, 0.05), (-0.45, y, 0.57))
        for j, mat in enumerate(("emerald", "teal", "amber")):
            m.sphere(mat, 0.05, (-1.05 + j*0.22, y, 0.62), seg=10, rings=8)
        m.box("steel", (0.55, 0.07, 0.04), (0.05, y, 0.6))
    # cloud puffs above
    for x, y, r in ((-1.0, 2.15, 0.42), (-0.45, 2.35, 0.55), (0.15, 2.15, 0.45)):
        m.sphere("white", r, (x, y, 0), scale=(1.15, 0.72, 0.9), seg=20, rings=14)
    m.box("white", (1.55, 0.4, 0.8), (-0.42, 1.98, 0))
    # shield with check
    shield = [(-0.55, 0.62), (0.55, 0.62), (0.55, -0.05), (0.3, -0.5),
              (0, -0.72), (-0.3, -0.5), (-0.55, -0.05)]
    m.prism("teal", shield, 0.16, at=(1.15, 1.05, 0.45), rot=(0, -0.3, 0))
    inner = [(x*0.78, y*0.8 + 0.03) for x, y in shield]
    m.prism("navy", inner, 0.18, at=(1.15, 1.05, 0.46), rot=(0, -0.3, 0))
    m.box("emerald", (0.42, 0.11, 0.06), (1.02, 0.98, 0.62), rot=(0, -0.3, 0.7))
    m.box("emerald", (0.62, 0.11, 0.06), (1.3, 1.12, 0.6), rot=(0, -0.3, -0.65))
    return m

MODELS = {"warehouse": warehouse, "analytics": analytics, "barcode": barcode,
          "expiry": expiry, "assistant": assistant, "cloud": cloud}

if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, fn in MODELS.items():
        size, tris, _ = write_glb(fn(), OUT / f"{name}.glb", name)
        print(f"{name}.glb {size} bytes {tris} tris")


def model_bytes(name):
    """Deterministic GLB bytes for a model (same bytes as web/models/*.glb).
    Used on Vercel where binary files cannot be pushed via the GitHub
    connector; the generator code is the source of truth."""
    return write_glb(MODELS[name](), None, name)[2]
