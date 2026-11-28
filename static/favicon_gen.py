"""Genera el favicon de Ads Command Center (hexágono + línea de crecimiento) en dos variantes."""
import sys, pathlib
from PIL import Image, ImageDraw
OUT = pathlib.Path(sys.argv[1])
LIME, INK = (215, 255, 58), (24, 24, 27)
N = 1024
U = 36                      # px por unidad del viewBox 24x24 original
def P(x, y): return ((x - 12) * U + N / 2, (y - 12) * U + N / 2)
HEX = [P(12, 2), P(21, 7), P(21, 17), P(12, 22), P(3, 17), P(3, 7)]
LINEA = [P(7.2, 14.8), P(10.2, 10.9), P(12.7, 13.3), P(16.6, 8.4)]
def icono(fondo, trazo):
    im = Image.new("RGBA", (N, N), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, N - 1, N - 1], radius=230, fill=fondo)
    capa = Image.new("RGBA", (N, N), (0, 0, 0, 0)); ImageDraw.Draw(capa).polygon(HEX, fill=trazo + (30,))
    im = Image.alpha_composite(im, capa); d = ImageDraw.Draw(im)             # relleno suave del hexágono
    d.line(HEX + [HEX[0], HEX[1]], fill=trazo, width=int(1.9 * U), joint="curve")
    d.line(LINEA, fill=trazo, width=int(2.3 * U), joint="curve")
    for x, y in (LINEA[0],):                                              # tapa redonda al inicio
        r = 1.15 * U; d.ellipse([x - r, y - r, x + r, y + r], fill=trazo)
    x, y = LINEA[-1]; r = 1.75 * U; d.ellipse([x - r, y - r, x + r, y + r], fill=trazo)   # punto final: "el dato de hoy"
    return im
for nombre, fondo, trazo in (("A_lima", LIME, INK), ("B_oscuro", INK, LIME)):
    big = icono(fondo, trazo); big.save(OUT / f"{nombre}_1024.png")
    # hoja de prueba: tamaños reales sobre pestaña clara y oscura
    hoja = Image.new("RGB", (560, 200), (240, 240, 240)); ImageDraw.Draw(hoja).rectangle([0, 100, 560, 200], fill=(40, 40, 44))
    x = 16
    for s in (16, 32, 48, 64):
        ic = big.resize((s, s), Image.LANCZOS)
        hoja.paste(ic, (x, 50 - s // 2), ic); hoja.paste(ic, (x, 150 - s // 2), ic); x += s + 30
    z = big.resize((16, 16), Image.LANCZOS).resize((96, 96), Image.NEAREST)  # 16 px ampliado para ver píxeles
    hoja.paste(z, (330, 2), z); z2 = big.resize((32, 32), Image.LANCZOS).resize((96, 96), Image.NEAREST); hoja.paste(z2, (440, 102), z2)
    hoja.save(OUT / f"{nombre}_prueba.png")
print("ok")
