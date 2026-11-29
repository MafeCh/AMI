#!/usr/bin/env python3
"""
prueba_acs712.py
Prueba en DC del ACS712-20A (CH3) y de la tensión de los paneles (CH4)
con el MCP3008 en SPI0 / CE0 de la Raspberry Pi 5.

Uso, en este orden:
  python3 prueba_acs712.py --cero      1) Con 0 A por el sensor: guarda el cero
  python3 prueba_acs712.py             2) Muestra corriente y tensión cada segundo
  python3 prueba_acs712.py --puntos    3) Compara contra un amperímetro u osciloscopio,
                                          ajusta la recta y calcula el error por punto
  python3 prueba_acs712.py --tension   4) Ajusta la tensión contra el multímetro (factor_v)
  python3 prueba_acs712.py --componentes  Calibra con los valores reales de resistencias y
                                          tensiones (alternativa a --puntos y --tension)

Requisitos: SPI habilitado (raspi-config) y  sudo apt install python3-spidev
"""

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime

try:
    import spidev
except ImportError:
    spidev = None

# ------------------------------------------------------------------
# Configuración del montaje
# ------------------------------------------------------------------
CANAL_I = 3            # Salida del ACS712 tras el divisor 10k / (10k+10k)
CANAL_V = 4            # Panel (+) tras el divisor 100k / 10k
VREF = 3.3             # Mide el pin 15 del MCP3008 y pon aquí el valor real
DIV_I = 1.5            # (10k + 20k) / 20k
SENS_ACS = 0.100       # V/A del ACS712-20A (185 mV/A el de 5 A, 66 mV/A el de 30 A)
DIV_V = 11.0           # (100k + 10k) / 10k
SPI_HZ = 1_000_000
ARCHIVO_CAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibracion_acs712.json")


# ------------------------------------------------------------------
# Hardware
# ------------------------------------------------------------------
def abrir_spi():
    if spidev is None:
        sys.exit("Falta spidev: sudo apt install python3-spidev (y habilita SPI con raspi-config)")
    spi = spidev.SpiDev()
    spi.open(0, 0)
    spi.max_speed_hz = SPI_HZ
    spi.mode = 0
    return spi


def leer(spi, canal):
    r = spi.xfer2([1, (8 + canal) << 4, 0])
    return ((r[1] & 3) << 8) | r[2]


def promedio(spi, canal, segundos=0.5):
    """Promedia muchas lecturas para reducir el ruido del ACS712.
    0,5 s cubre ciclos completos del rizado de 60 Hz si lo hubiera."""
    vals = []
    fin = time.perf_counter() + segundos
    while time.perf_counter() < fin:
        vals.append(leer(spi, canal))
    n = len(vals)
    media = sum(vals) / n
    desv = (sum((x - media) ** 2 for x in vals) / n) ** 0.5
    return media, desv, min(vals), max(vals), n


def promedio_robusto(spi, canal, segundos=2.0):
    """Promedia descartando lecturas sueltas en 0 o 1023 (picos de ruido o de
    contacto). Devuelve media, desviación, fracción de lecturas extremas y total."""
    vals = []
    fin = time.perf_counter() + segundos
    while time.perf_counter() < fin:
        vals.append(leer(spi, canal))
    buenas = [x for x in vals if 0 < x < 1023]
    frac = 1 - len(buenas) / len(vals)
    if not buenas:
        return None, None, 1.0, len(vals)
    m = sum(buenas) / len(buenas)
    d = (sum((x - m) ** 2 for x in buenas) / len(buenas)) ** 0.5
    return m, d, frac, len(vals)


# ------------------------------------------------------------------
# Calibración
# ------------------------------------------------------------------
def cargar_cal():
    cal = {"cero": 1023 * 2.5 / DIV_I / VREF,          # valor teórico con 0 A
           "a_por_cuenta": VREF / 1023 * DIV_I / SENS_ACS,
           "factor_v": 1.0,
           "offset_v": 0.0}
    if os.path.exists(ARCHIVO_CAL):
        with open(ARCHIVO_CAL) as f:
            cal.update(json.load(f))
    return cal


def guardar_cal(cal):
    with open(ARCHIVO_CAL, "w") as f:
        json.dump(cal, f, indent=2)
    print(f"Calibración guardada en {ARCHIVO_CAL}")


def corriente(cuentas, cal):
    return (cuentas - cal["cero"]) * cal["a_por_cuenta"]


def tension(cuentas, cal):
    return cuentas * VREF / 1023 * DIV_V * cal["factor_v"] + cal.get("offset_v", 0.0)


# ------------------------------------------------------------------
# Modos
# ------------------------------------------------------------------
def modo_cero(spi):
    cal = cargar_cal()
    input("Asegúrate de que NO circule corriente por el ACS712 y pulsa Enter...")
    m, d, lo, hi, n = promedio(spi, CANAL_I, 3.0)
    print(f"CH{CANAL_I}: promedio {m:.2f} cuentas ({m * VREF / 1023:.3f} V en el pin), "
          f"ruido {d:.2f} cuentas rms, rango {lo}-{hi}, {n} lecturas")
    teorico = 1023 * 2.5 / DIV_I / VREF
    if abs(m - teorico) > 40:
        print(f"Aviso: se esperaban unas {teorico:.0f} cuentas. Revisa que el ACS712 "
              "esté a 5 V y el divisor 10k / 20k.")
    cal["cero"] = m
    guardar_cal(cal)


def modo_medir(spi, archivo_csv):
    cal = cargar_cal()
    if not os.path.exists(ARCHIVO_CAL):
        print("Sin calibración guardada: usando valores teóricos. Ejecuta primero --cero.\n")
    escritor = None
    if archivo_csv:
        f = open(archivo_csv, "a", newline="")
        escritor = csv.writer(f)
        if f.tell() == 0:
            escritor.writerow(["fecha_hora", "corriente_a", "tension_v", "potencia_w"])
    print("Midiendo. Ctrl+C para salir.\n")
    while True:
        mi, di, lo, hi, n = promedio(spi, CANAL_I)
        mv, _, _, _, _ = promedio(spi, CANAL_V, 0.1)
        i = corriente(mi, cal)
        v = tension(mv, cal)
        aviso = ""
        if lo <= 1 or hi >= 1022:
            aviso = "  << canal de corriente saturado"
        elif mv >= 1015:
            aviso = "  << canal de tensión saturado"
        print(f"I = {i:7.3f} A  (±{di * cal['a_por_cuenta']:.3f} A ruido)   "
              f"V = {v:6.2f} V   P = {v * i:7.2f} W   [{n} lecturas]{aviso}")
        if escritor:
            escritor.writerow([datetime.now().isoformat(timespec="seconds"),
                               f"{i:.4f}", f"{v:.3f}", f"{v * i:.3f}"])
            f.flush()
        time.sleep(0.4)


def ajuste_lineal(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    pend = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return pend, my - pend * mx


def modo_puntos(spi, archivo_csv):
    cal = cargar_cal()
    print("Registro de puntos. Para cada punto ajusta la corriente, espera que se")
    print("estabilice y escribe lo que marca la referencia (multímetro u osciloscopio).")
    print("Escribe 'fin' para terminar. Incluye 0 A y, si puedes, valores negativos.\n")
    puntos = []
    while True:
        t = input("Corriente de referencia en A (o 'fin'): ").strip().replace(",", ".")
        if t.lower() == "fin":
            break
        try:
            ref = float(t)
        except ValueError:
            print("Escribe un número, por ejemplo 1.5")
            continue
        m, d, frac, n = promedio_robusto(spi, CANAL_I, 2.0)
        if m is None or frac > 0.01:
            print(f"Canal saturado ({frac * 100:.1f} % de lecturas en 0 o 1023), punto descartado.")
            continue
        if frac > 0:
            print(f"   (se ignoraron {frac * n:.0f} lecturas sueltas en 0 o 1023 de {n})")
        med = corriente(m, cal)
        puntos.append((ref, m, med))
        print(f"   cuentas {m:.2f}  ->  medido {med:.3f} A\n")

    if len(puntos) < 2:
        print("Se necesitan al menos 2 puntos.")
        return

    refs = [p[0] for p in puntos]
    cuentas = [p[1] for p in puntos]
    pend, inter = ajuste_lineal(cuentas, refs)       # A = pend · cuentas + inter
    cero_nuevo = -inter / pend

    print("\nResultados con la calibración anterior y con la nueva:")
    print(f"{'Ref (A)':>8} {'Antes (A)':>10} {'Error':>8} {'Después (A)':>12} {'Error':>8}")
    filas = []
    for ref, c, med in puntos:
        nuevo = pend * c + inter
        e1 = (med - ref) / ref * 100 if abs(ref) >= 0.2 else None
        e2 = (nuevo - ref) / ref * 100 if abs(ref) >= 0.2 else None
        f1 = f"{e1:7.2f}%" if e1 is not None else "    --  "
        f2 = f"{e2:7.2f}%" if e2 is not None else "    --  "
        print(f"{ref:8.3f} {med:10.3f} {f1} {nuevo:12.3f} {f2}")
        filas.append([ref, f"{c:.2f}", f"{med:.4f}", f"{nuevo:.4f}",
                      f"{e1:.3f}" if e1 is not None else "", f"{e2:.3f}" if e2 is not None else ""])
    print("\n(El error no se calcula por debajo de 0,2 A, donde el porcentaje pierde sentido.)")
    print(f"Sensibilidad efectiva: {1 / pend * DIV_I / (1023 / VREF) * 1000:.1f} mV/A en OUT "
          f"(nominal {SENS_ACS * 1000:.0f} mV/A)")

    if archivo_csv:
        with open(archivo_csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ref_a", "cuentas", "medido_antes_a", "medido_despues_a",
                        "error_antes_pct", "error_despues_pct"])
            w.writerows(filas)
        print(f"Puntos guardados en {archivo_csv}")

    if input("\n¿Guardar la nueva calibración? (s/n): ").strip().lower() == "s":
        cal["cero"] = cero_nuevo
        cal["a_por_cuenta"] = pend
        guardar_cal(cal)


def modo_tension(spi):
    """Ajusta la tensión comparándola con el multímetro: escala (factor_v) y
    desfase (offset_v). Con un solo punto, o puntos muy parecidos, solo la escala."""
    cal = cargar_cal()
    print("Calibración de la tensión (CH%d). Para cada punto, mide con el multímetro" % CANAL_V)
    print("en los MISMOS puntos que usa el divisor: el tornillo IP+ del ACS712 y el riel GND.")
    print("Toma puntos estables y lo más distintos posible (por ejemplo 3, 10 y 20 V).")
    print("Escribe 'fin' para terminar.\n")
    puntos = []
    while True:
        t = input("Tensión del multímetro en V (o 'fin'): ").strip().replace(",", ".")
        if t.lower() == "fin":
            break
        try:
            ref = float(t)
        except ValueError:
            print("Escribe un número, por ejemplo 20.8")
            continue
        m, d, frac, n = promedio_robusto(spi, CANAL_V, 2.0)
        if m is None or frac > 0.01:
            print(f"Canal saturado ({frac * 100:.1f} % de lecturas en 0 o 1023), punto descartado.")
            continue
        crudo = m * VREF / 1023 * DIV_V            # sin calibración
        puntos.append((ref, crudo))
        print(f"   cuentas {m:.1f} (±{d:.1f})  ->  programa {tension(m, cal):.2f} V\n")
    if not puntos:
        return
    refs = [p[0] for p in puntos]
    crudos = [p[1] for p in puntos]
    if len(puntos) >= 2 and max(refs) - min(refs) >= 3:
        factor, offset = ajuste_lineal(crudos, refs)
        modelo = "escala y desfase"
    else:
        factor, offset = sum(r * c for r, c in puntos) / sum(c * c for c in crudos), 0.0
        modelo = "solo escala (para el desfase hacen falta puntos separados al menos 3 V)"
    print(f"{'Multímetro':>11} {'Antes':>9} {'Error':>9} {'Después':>9} {'Error':>9}")
    for ref, crudo in puntos:
        antes = crudo * cal["factor_v"] + cal.get("offset_v", 0.0)
        despues = crudo * factor + offset
        print(f"{ref:11.2f} {antes:9.2f} {antes - ref:+8.2f}V {despues:9.2f} {despues - ref:+8.2f}V")
    print(f"\nAjuste: {modelo}")
    print(f"factor_v = {factor:.4f}   offset_v = {offset:+.3f} V")
    if input("¿Guardar? (s/n): ").strip().lower() == "s":
        cal["factor_v"] = factor
        cal["offset_v"] = offset
        guardar_cal(cal)

def pedir_valor(texto, nominal):
    t = input(f"{texto} [Enter = {nominal}]: ").strip().replace(",", ".")
    if not t:
        return nominal
    try:
        return float(t)
    except ValueError:
        print("   valor no válido, se usa el nominal")
        return nominal


def modo_componentes():
    """Calcula la calibración a partir de los valores reales de los componentes,
    medidos con el multímetro (sin comparar corrientes ni tensiones del panel)."""
    cal = cargar_cal()
    print("Calibración con los valores reales de los componentes.")
    print("Mide las resistencias con la Pi APAGADA y sacando una patita de la protoboard,")
    print("para que no influyan otros caminos. Mide las tensiones con la Pi encendida.")
    print("Escribe cada valor en kΩ o en V. Enter deja el valor nominal.\n")

    print("Divisor del ACS712 (corriente):")
    r1 = pedir_valor("  Resistencia de arriba (OUT -> nodo), kΩ", 10.0)
    r2 = pedir_valor("  Las dos de abajo en serie (nodo -> GND), kΩ", 20.0)
    vcc = pedir_valor("  VCC del ACS712 (pin VCC del módulo), V", 5.0)
    vref = pedir_valor("  VREF del MCP3008 (pin 15), V", VREF)
    print("\nDivisor de la tensión del panel:")
    ra = pedir_valor("  Resistencia de arriba (panel -> nodo), kΩ", 100.0)
    rb = pedir_valor("  Resistencia de abajo (nodo -> GND), kΩ", 10.0)

    div_i = (r1 + r2) / r2
    sens = SENS_ACS * vcc / 5.0            # el ACS712 es ratiométrico
    a_por_cuenta = vref / 1023 * div_i / sens
    div_v = (ra + rb) / rb
    factor_v = div_v / DIV_V * vref / VREF  # tension() usa VREF y DIV_V nominales
    cero_teorico = (vcc / 2) / div_i * 1023 / vref

    print(f"\nDivisor del ACS712: {div_i:.4f} : 1 (nominal {DIV_I})")
    print(f"Sensibilidad del ACS712: {sens * 1000:.1f} mV/A (nominal {SENS_ACS * 1000:.0f})")
    print(f"Amperios por cuenta: {a_por_cuenta:.5f} (antes {cal['a_por_cuenta']:.5f})")
    print(f"Cero teórico: {cero_teorico:.1f} cuentas (guardado con --cero: {cal['cero']:.1f})")
    print(f"Divisor de tensión: {div_v:.3f} : 1 (nominal {DIV_V})  ->  factor_v = {factor_v:.4f}")
    if input("\n¿Guardar amperios por cuenta y factor_v? (s/n): ").strip().lower() == "s":
        cal["a_por_cuenta"] = a_por_cuenta
        cal["factor_v"] = factor_v
        cal["offset_v"] = 0.0
        guardar_cal(cal)
        print("El cero no se cambia: sigue siendo el medido con --cero, que es más exacto.")


def main():
    ap = argparse.ArgumentParser(description="Prueba DC del ACS712 y tensión de paneles")
    ap.add_argument("--cero", action="store_true", help="guarda la lectura con 0 A")
    ap.add_argument("--puntos", action="store_true", help="compara contra una referencia")
    ap.add_argument("--tension", action="store_true", help="calibra la tensión con el multímetro")
    ap.add_argument("--componentes", action="store_true", help="calibra con los valores medidos de resistencias y tensiones")
    ap.add_argument("--csv", help="archivo CSV de salida")
    args = ap.parse_args()
    if args.componentes:
        modo_componentes()
        return
    spi = abrir_spi()
    try:
        if args.cero:
            modo_cero(spi)
        elif args.puntos:
            modo_puntos(spi, args.csv)
        elif args.tension:
            modo_tension(spi)
        else:
            modo_medir(spi, args.csv)
    except KeyboardInterrupt:
        print("\nFin.")
    finally:
        spi.close()


if __name__ == "__main__":
    main()
