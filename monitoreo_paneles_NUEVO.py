#!/usr/bin/env python3
"""
monitoreo_paneles.py
Monitoreo continuo de la entrada de los paneles: corriente (ACS712-20A en CH3)
y tensión (divisor 100k/10k en CH4) con el MCP3008 de la Raspberry Pi 5.

Qué guarda (en la carpeta de datos):
  AAAA-MM-DD.csv       un registro por intervalo (por defecto, 1 por minuto)
  resumen_diario.csv   energía del día, potencia y corriente máximas, horas de generación

Cuándo se detiene:
  --duracion 8h        tras un tiempo (s, m, h o d: 30m, 8h, 3d)
  --hasta "2026-11-20 18:00"   a una fecha y hora
  Sin ninguna de las dos, sigue hasta Ctrl+C, apagar la Pi o
  'sudo systemctl stop monitoreo-paneles' si corre como servicio.
  Al detenerse, siempre cierra el intervalo en curso y actualiza el resumen.

Ejemplos:
  python3 monitoreo_paneles.py --duracion 10m --intervalo 10     prueba corta
  nohup python3 monitoreo_paneles.py --hasta "2026-11-21 18:00" > log.txt 2>&1 &

Usa la calibración guardada por prueba_acs712.py (calibracion_acs712.json),
así que ambos scripts deben estar en la misma carpeta.
"""

import argparse
import csv
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta

# ------------------------------------------------------------------
# Configuración del montaje (igual que en prueba_acs712.py)
# ------------------------------------------------------------------
CANAL_I = 3            # Salida del ACS712 tras el divisor 10k / (10k+10k)
CANAL_V = 4            # Panel (+) tras el divisor 100k / 10k
VREF = 3.3
DIV_I = 1.5
SENS_ACS = 0.100
DIV_V = 11.0
SPI_HZ = 1_000_000

UMBRAL_I = 0.10        # A. Por debajo, la corriente se toma como 0 para la energía
                       # (evita que el ruido del ACS712 sume energía de noche)
UMBRAL_GENERACION = 1.0  # W. Un intervalo cuenta como "con generación" por encima de esto
HUECO_MAX = 10.0       # s. Si pasa más tiempo entre lecturas, no se integra el hueco

DIR = os.path.dirname(os.path.abspath(__file__))
ARCHIVO_CAL = os.path.join(DIR, "calibracion_acs712.json")

COLUMNAS = ["fecha_hora", "corriente_prom_a", "corriente_max_a", "tension_prom_v",
            "tension_max_v", "potencia_prom_w", "potencia_max_w",
            "energia_intervalo_wh", "energia_dia_wh", "lecturas", "saturado"]
COLUMNAS_RESUMEN = ["fecha", "energia_wh", "potencia_max_w", "hora_potencia_max",
                    "corriente_max_a", "tension_max_v", "horas_generacion",
                    "registros", "estado"]


# ------------------------------------------------------------------
# Calibración y conversión
# ------------------------------------------------------------------
def cargar_cal():
    cal = {"cero": 1023 * 2.5 / DIV_I / VREF,
           "a_por_cuenta": VREF / 1023 * DIV_I / SENS_ACS,
           "factor_v": 1.0,
           "offset_v": 0.0}
    existe = os.path.exists(ARCHIVO_CAL)
    if existe:
        with open(ARCHIVO_CAL) as f:
            cal.update(json.load(f))
    return cal, existe


def corriente(cuentas, cal):
    return (cuentas - cal["cero"]) * cal["a_por_cuenta"]


def tension(cuentas, cal):
    return cuentas * VREF / 1023 * DIV_V * cal["factor_v"] + cal.get("offset_v", 0.0)


def fmt(x, d):
    """Formatea con d decimales sin mostrar '-0.00' por el ruido alrededor de cero."""
    return f"{round(x, d) + 0.0:.{d}f}"


# ------------------------------------------------------------------
# Lógica de registro (independiente del hardware, para poder probarla)
# ------------------------------------------------------------------
class Registro:
    def __init__(self, carpeta, intervalo):
        self.carpeta = carpeta
        self.intervalo = intervalo
        os.makedirs(carpeta, exist_ok=True)
        self.dia = None
        self.inicio_intervalo = None
        self.t_ultima = None
        self.p_ultima = 0.0
        self._reiniciar_intervalo()
        self.energia_dia = 0.0
        self.resumen = None

    # -- intervalos -------------------------------------------------
    def _reiniciar_intervalo(self):
        self.suma_i = self.suma_v = self.suma_p = 0.0
        self.max_i = self.max_v = self.max_p = float("-inf")
        self.n = 0
        self.e_intervalo = 0.0
        self.saturado = False

    def _inicio_de(self, t):
        seg = t.hour * 3600 + t.minute * 60 + t.second
        base = seg - seg % self.intervalo
        return t.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(seconds=base)

    def _archivo_dia(self, dia):
        return os.path.join(self.carpeta, f"{dia.isoformat()}.csv")

    def _abrir_dia(self, dia):
        """Prepara el día. Si ya hay datos de hoy (p. ej. tras un reinicio),
        recupera la energía acumulada y los máximos para continuar."""
        self.dia = dia
        self.energia_dia = 0.0
        self.resumen = {"pmax": 0.0, "hora_pmax": "", "imax": 0.0, "vmax": 0.0,
                        "min_gen": 0, "registros": 0}
        ruta = self._archivo_dia(dia)
        if os.path.exists(ruta):
            with open(ruta, newline="") as f:
                filas = list(csv.DictReader(f))
            for fila in filas:
                self._acumular_resumen(fila)
            if filas:
                self.energia_dia = float(filas[-1]["energia_dia_wh"])
                ultima = datetime.fromisoformat(filas[-1]["fecha_hora"])
                if ultima > datetime.now() + timedelta(minutes=5):
                    print("AVISO: el último registro es posterior a la hora actual. "
                          "La hora de la Pi puede estar atrasada.", flush=True)

    def _acumular_resumen(self, fila):
        r = self.resumen
        p = float(fila["potencia_max_w"])
        if p > r["pmax"]:
            r["pmax"], r["hora_pmax"] = p, fila["fecha_hora"][11:16]
        r["imax"] = max(r["imax"], float(fila["corriente_max_a"]))
        r["vmax"] = max(r["vmax"], float(fila["tension_max_v"]))
        if float(fila["potencia_prom_w"]) > UMBRAL_GENERACION:
            r["min_gen"] += self.intervalo / 60
        r["registros"] += 1

    # -- entrada de lecturas -----------------------------------------
    def agregar(self, t, i, v, saturado=False):
        """Recibe una lectura (hora, corriente A, tensión V)."""
        if self.inicio_intervalo is None:
            self._abrir_dia(t.date())
            self.inicio_intervalo = self._inicio_de(t)
        while t >= self.inicio_intervalo + timedelta(seconds=self.intervalo):
            self._cerrar_intervalo()

        i_e = i if abs(i) >= UMBRAL_I else 0.0
        p = v * i_e
        if self.t_ultima is not None:
            dt = (t - self.t_ultima).total_seconds()
            if 0 < dt <= HUECO_MAX:
                e = (p + self.p_ultima) / 2 * dt / 3600   # trapecio, en Wh
                self.e_intervalo += e
                self.energia_dia += e
        self.t_ultima, self.p_ultima = t, p

        self.suma_i += i
        self.suma_v += v
        self.suma_p += p
        self.max_i = max(self.max_i, i)
        self.max_v = max(self.max_v, v)
        self.max_p = max(self.max_p, p)
        self.n += 1
        self.saturado = self.saturado or saturado

    def _cerrar_intervalo(self):
        """Escribe el intervalo terminado y avanza al siguiente."""
        if self.n > 0:
            fila = {
                "fecha_hora": self.inicio_intervalo.isoformat(timespec="seconds"),
                "corriente_prom_a": fmt(self.suma_i / self.n, 3),
                "corriente_max_a": fmt(self.max_i, 3),
                "tension_prom_v": fmt(self.suma_v / self.n, 2),
                "tension_max_v": fmt(self.max_v, 2),
                "potencia_prom_w": fmt(self.suma_p / self.n, 2),
                "potencia_max_w": fmt(self.max_p, 2),
                "energia_intervalo_wh": fmt(self.e_intervalo, 4),
                "energia_dia_wh": fmt(self.energia_dia, 3),
                "lecturas": self.n,
                "saturado": "si" if self.saturado else "no",
            }
            ruta = self._archivo_dia(self.dia)
            nuevo = not os.path.exists(ruta)
            with open(ruta, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COLUMNAS)
                if nuevo:
                    w.writeheader()
                w.writerow(fila)
            self._acumular_resumen(fila)
            print(f"{fila['fecha_hora']}  I {fila['corriente_prom_a']} A  "
                  f"V {fila['tension_prom_v']} V  P {fila['potencia_prom_w']} W  "
                  f"E hoy {fila['energia_dia_wh']} Wh"
                  + ("  << SATURADO" if self.saturado else ""), flush=True)
        self._reiniciar_intervalo()
        siguiente = self.inicio_intervalo + timedelta(seconds=self.intervalo)
        if siguiente.date() != self.dia:
            self.escribir_resumen("completo")
            self._abrir_dia(siguiente.date())
            self.t_ultima = None      # la energía del día nuevo empieza en cero
        self.inicio_intervalo = siguiente

    def escribir_resumen(self, estado):
        """Agrega o reemplaza la fila del día en resumen_diario.csv."""
        if self.dia is None or self.resumen["registros"] == 0:
            return
        r = self.resumen
        fila = {"fecha": self.dia.isoformat(), "energia_wh": fmt(self.energia_dia, 2),
                "potencia_max_w": f"{r['pmax']:.2f}", "hora_potencia_max": r["hora_pmax"],
                "corriente_max_a": f"{r['imax']:.3f}", "tension_max_v": f"{r['vmax']:.2f}",
                "horas_generacion": f"{r['min_gen'] / 60:.2f}",
                "registros": r["registros"], "estado": estado}
        ruta = os.path.join(self.carpeta, "resumen_diario.csv")
        filas = []
        if os.path.exists(ruta):
            with open(ruta, newline="") as f:
                filas = [x for x in csv.DictReader(f) if x["fecha"] != fila["fecha"]]
        filas.append(fila)
        filas.sort(key=lambda x: x["fecha"])
        with open(ruta, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNAS_RESUMEN)
            w.writeheader()
            w.writerows(filas)

    def terminar(self):
        """Cierra el intervalo en curso y deja el resumen del día al día."""
        if self.inicio_intervalo is not None and self.n > 0:
            self._cerrar_intervalo()
        self.escribir_resumen("parcial")


# ------------------------------------------------------------------
# Hardware
# ------------------------------------------------------------------
def abrir_spi():
    try:
        import spidev
    except ImportError:
        sys.exit("Falta spidev: sudo apt install python3-spidev (y habilita SPI con raspi-config)")
    spi = spidev.SpiDev()
    spi.open(0, 0)
    spi.max_speed_hz = SPI_HZ
    spi.mode = 0
    return spi


def leer(spi, canal):
    r = spi.xfer2([1, (8 + canal) << 4, 0])
    return ((r[1] & 3) << 8) | r[2]


def promedio(spi, canal, segundos):
    s = n = 0
    lo, hi = 1023, 0
    fin = time.perf_counter() + segundos
    while time.perf_counter() < fin:
        x = leer(spi, canal)
        s += x
        n += 1
        lo, hi = min(lo, x), max(hi, x)
    return s / n, lo, hi


# ------------------------------------------------------------------
# Programa principal
# ------------------------------------------------------------------
def leer_duracion(texto):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd])\s*", texto.lower())
    if not m:
        raise argparse.ArgumentTypeError("usa un número y una unidad: 30m, 8h, 3d")
    n, u = float(m.group(1)), m.group(2)
    return timedelta(seconds=n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[u])


def main():
    ap = argparse.ArgumentParser(description="Monitoreo continuo de los paneles")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--duracion", type=leer_duracion, help="tiempo de registro: 30m, 8h, 3d")
    g.add_argument("--hasta", help='fecha y hora de fin: "AAAA-MM-DD HH:MM"')
    ap.add_argument("--intervalo", type=int, default=60,
                    help="segundos por registro (por defecto 60; debe dividir a 86400)")
    ap.add_argument("--carpeta", default=os.path.join(DIR, "datos"),
                    help="carpeta donde guardar los datos")
    args = ap.parse_args()

    if args.intervalo < 2 or 86400 % args.intervalo:
        sys.exit("El intervalo debe ser de al menos 2 s y dividir exacto un día (10, 30, 60, 300...).")

    ahora = datetime.now()
    fin = None
    if args.duracion:
        fin = ahora + args.duracion
    elif args.hasta:
        try:
            fin = datetime.strptime(args.hasta, "%Y-%m-%d %H:%M")
        except ValueError:
            sys.exit('Formato de --hasta: "AAAA-MM-DD HH:MM", por ejemplo "2026-11-21 18:00"')
        if fin <= ahora:
            sys.exit(f"La hora de fin ({fin}) ya pasó. La hora actual de la Pi es {ahora:%Y-%m-%d %H:%M}.")

    cal, calibrado = cargar_cal()
    reg = Registro(args.carpeta, args.intervalo)
    spi = abrir_spi()

    detener = {"motivo": None}
    def al_recibir(sig, _frame):
        detener["motivo"] = "señal de detención recibida"
    signal.signal(signal.SIGTERM, al_recibir)
    signal.signal(signal.SIGINT, al_recibir)

    print(f"Inicio: {ahora:%Y-%m-%d %H:%M:%S}  (revisa que la fecha y hora sean correctas)")
    print(f"Fin: {fin:%Y-%m-%d %H:%M:%S}" if fin else "Fin: sin límite (Ctrl+C o systemctl stop)")
    print(f"Intervalo: {args.intervalo} s   Datos en: {os.path.abspath(args.carpeta)}")
    if not calibrado:
        print("AVISO: sin calibracion_acs712.json; se usan valores teóricos. "
              "Ejecuta antes prueba_acs712.py --cero.")
    print(flush=True)

    try:
        while detener["motivo"] is None:
            if fin and datetime.now() >= fin:
                detener["motivo"] = "fin programado alcanzado"
                break
            mi, lo, hi = promedio(spi, CANAL_I, 0.5)
            mv, _, vhi = promedio(spi, CANAL_V, 0.1)
            sat = lo <= 1 or hi >= 1022 or vhi >= 1022
            reg.agregar(datetime.now(), corriente(mi, cal), tension(mv, cal), sat)
            time.sleep(0.4)
    finally:
        reg.terminar()
        spi.close()
        print(f"\nMedición detenida: {detener['motivo'] or 'error'} "
              f"({datetime.now():%Y-%m-%d %H:%M:%S}).", flush=True)


if __name__ == "__main__":
    main()
