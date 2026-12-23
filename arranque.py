"""
arranque.py
Lo que corre el contenedor. Streamlit no ejecuta app.py hasta que alguien abre la página: sin
esto, después de cada despliegue nada trabajaba (ni el gasto, ni las reglas, ni encender y apagar)
hasta esa primera visita. Aquí los trabajos arrancan de una vez, en el mismo proceso.
"""
import os
import sys


def main() -> None:
    try:
        import servicios
        servicios.iniciar()
        print("[arranque] trabajos en segundo plano iniciados", flush=True)
    except Exception as e:
        # La página abre igual; al visitarla se intenta otra vez.
        print(f"[arranque] no se pudieron iniciar los trabajos ({type(e).__name__})", flush=True)
    from streamlit.web.cli import main as streamlit
    sys.argv = ["streamlit", "run", "app.py", f"--server.port={os.getenv('PORT') or '8501'}",
                "--server.address=0.0.0.0", "--server.headless=true"]
    sys.exit(streamlit())


if __name__ == "__main__":
    main()
