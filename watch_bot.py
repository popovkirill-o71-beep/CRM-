"""Run the local CRM bot and reload it when its Python source changes."""

import subprocess
import sys
import time
from pathlib import Path


def stop(process):
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def watch(script):
    process = None
    previous = None
    try:
        while True:
            try:
                source = script.read_bytes()
            except (FileNotFoundError, PermissionError):
                time.sleep(1)
                continue
            if source != previous:
                previous = source
                try:
                    compile(source, str(script), "exec")
                except SyntaxError as error:
                    print(f"Код не перезагружен: строка {error.lineno}, {error.msg}.", flush=True)
                else:
                    if process is not None:
                        print("Код изменился. Перезапускаю бота.", flush=True)
                    stop(process)
                    process = subprocess.Popen([sys.executable, str(script)], cwd=script.parent)
            if process is not None and process.poll() is not None:
                print("Бот остановился. Жду следующего изменения кода.", flush=True)
                process = None
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nРежим автоматической перезагрузки остановлен.", flush=True)
    finally:
        stop(process)


if __name__ == "__main__":
    watch(Path(__file__).resolve().with_name("crm_bot.py"))
