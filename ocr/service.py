import base64
import binascii
import hmac
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from claude import Indisponivel
from receita import campos_estruturados, mesma_leitura, processar

MAX_BYTES = 8 * 1024 * 1024
MAX_RECEITA_IMAGEM_BYTES = 15 * 1024 * 1024 // 2
MAX_PAGES = 10
MAX_TEXT_PER_PAGE = 12_000
TIMEOUT = 25
RECEITA_TIMEOUT = 45
RECEITA_OCR_TIMEOUT = 12
RECEITA_BODY_LIMIT = 4 * ((MAX_BYTES + 2) // 3) + 66 * 1024
RECEITA_ROTAS = {"/v1/receitas/conferir": "conferir", "/v1/receitas/extrair": "extrair"}
TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}
PROCESSAMENTO = threading.BoundedSemaphore(1)


def run(args, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(args, TIMEOUT)
    return subprocess.run(
        args, timeout=remaining, check=True, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        env={"PATH": os.defpath, "LC_ALL": "C.UTF-8",
             "XDG_CACHE_HOME": "/tmp/cache", "OMP_THREAD_LIMIT": "1"},
    ).stdout


def read_image(path, deadline):
    return run(["tesseract", str(path), "stdout", "-l", "por"], deadline).strip()


def render_page(path, page, deadline):
    prefix = path.with_name("render")
    run(["pdftoppm", "-f", str(page), "-l", str(page), "-singlefile",
         "-scale-to", "1800", "-png", str(path), str(prefix)], deadline)
    return prefix.with_suffix(".png")


def pdf_page_count(path, deadline):
    info = run(["pdfinfo", str(path)], deadline)
    match = re.search(r"^Pages:\s+(\d+)", info, re.MULTILINE)
    count = int(match[1]) if match else 0
    if not 1 <= count <= MAX_PAGES:
        raise ValueError("O PDF precisa ter de 1 a 10 páginas.")

    return count


def extract(path, mime, deadline=None, count=None):
    deadline = deadline if deadline is not None else time.monotonic() + TIMEOUT
    if mime != "application/pdf":
        text = read_image(path, deadline)
        if len(text) > MAX_TEXT_PER_PAGE:
            raise ValueError('Texto da página acima do limite.')
        return [{"page": 1, "source": "ocr", "text": text}]

    count = count if count is not None else pdf_page_count(path, deadline)
    texts = run(["pdftotext", "-layout", str(path), "-"], deadline).split("\f")
    pages = []
    for page in range(1, count + 1):
        text = texts[page - 1].strip() if page <= len(texts) else ""
        source = "pdf_text"
        if not text:
            text = read_image(render_page(path, page, deadline), deadline)
            source = "ocr"
        if len(text) > MAX_TEXT_PER_PAGE:
            raise ValueError('Texto da página acima do limite.')
        pages.append({"page": page, "source": source, "text": text})
    return pages


def entrada_receita(body, op):
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError()
    mime, arquivo = data.get("mime"), data.get("arquivo")
    if not isinstance(mime, str) or mime not in TYPES:
        raise TypeError()
    if not isinstance(arquivo, str):
        raise ValueError()
    buffer = base64.b64decode(arquivo, validate=True)
    limite = MAX_BYTES if mime == "application/pdf" else MAX_RECEITA_IMAGEM_BYTES
    if not 1 <= len(buffer) <= limite:
        raise OverflowError()
    assinatura = {"application/pdf": b"%PDF-", "image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
    if not buffer.startswith(assinatura[mime]):
        raise ValueError()
    contexto = data.get("esperado" if op == "conferir" else "produtos")
    if op == "conferir":
        chaves = ("paciente", "prescritor", "produto", "quantidade", "cpf", "conselho", "numero", "uf")
        if not isinstance(contexto, dict):
            raise ValueError()
        valores = {k: contexto[k] for k in chaves if k in contexto}
        if not all(v is None or isinstance(v, str) and len(v) <= 300
                   or k == "quantidade" and type(v) in (int, float) and 0 <= v <= 10**9
                   for k, v in valores.items()):
            raise ValueError()
        contexto = valores
    elif not isinstance(contexto, list) or len(contexto) > 200 or not all(
            isinstance(p, str) and 0 < len(p) <= 300 for p in contexto):
        raise ValueError()
    return mime, buffer, contexto


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, fmt, *args):
        # A requisição contém dados da receita.
        pass

    def reply(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        token = os.environ.get("DOCSAPI_TOKEN")
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        if token and hmac.compare_digest(supplied, f"Bearer {token}".encode("utf-8")):
            return True
        self.reply(401, {"error": "Token ausente ou inválido."})
        return False

    def do_GET(self):
        if not self.authorized():
            return
        if self.path == "/healthz":
            return self.reply(200, {"ok": True})
        self.reply(404, {"error": "Rota não encontrada."})

    def do_POST(self):
        if not self.authorized():
            return
        if self.path not in RECEITA_ROTAS and self.path not in ("/extract", "/page"):
            return self.reply(404, {"error": "Rota não encontrada."})
        if not PROCESSAMENTO.acquire(blocking=False):
            return self.reply(503, {"error": "A leitura está ocupada. Tente novamente."})
        try:
            if self.path in RECEITA_ROTAS:
                return self.receita(RECEITA_ROTAS[self.path])
            return self.ocr()
        finally:
            PROCESSAMENTO.release()

    def ocr(self):
        mime = self.headers.get_content_type()
        if mime not in TYPES or (self.path == '/page' and mime != 'application/pdf'):
            return self.reply(415, {"error": "Formato incompatível com esta operação."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.reply(400, {"error": "Tamanho inválido."})
        if not 1 <= length <= MAX_BYTES:
            return self.reply(413, {"error": "O arquivo precisa ter até 8 MiB."})
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            return self.reply(408, {"error": "Envio do arquivo demorou demais."})
        if len(body) != length:
            return self.reply(400, {"error": "Arquivo incompleto."})

        try:
            start = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="ocr-") as temp:
                path = Path(temp) / ("entrada" + TYPES[mime])
                path.write_bytes(body)
                if self.path == '/page':
                    page = int(self.headers.get('X-OCR-Page', '0'))
                    if not 1 <= page <= pdf_page_count(path, start + TIMEOUT):
                        raise ValueError('Página inválida.')
                    image = render_page(path, page, start + TIMEOUT).read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    self.send_header('Content-Length', str(len(image)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    self.wfile.write(image)
                    return
                pages = extract(path, mime)
        except subprocess.TimeoutExpired:
            return self.reply(504, {"error": "A extração demorou demais."})
        except ValueError as error:
            return self.reply(422, {"error": str(error)})
        except (subprocess.CalledProcessError, FileNotFoundError):
            return self.reply(422, {"error": "Não foi possível ler o arquivo."})
        self.reply(200, {"pages": pages, "elapsedMs": round((time.monotonic() - start) * 1000)})

    def receita(self, op):
        self.close_connection = True
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "Envie um objeto JSON."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.reply(400, {"error": "Tamanho inválido."})
        if not 1 <= length <= RECEITA_BODY_LIMIT:
            return self.reply(413, {"error": "Arquivo acima do limite."})

        inicio = time.monotonic()
        upload = inicio + 5
        body = bytearray()
        try:
            while len(body) < length:
                restante = upload - time.monotonic()
                if restante <= 0:
                    raise TimeoutError()
                self.request.settimeout(restante)
                chunk = self.rfile.read1(min(65536, length - len(body)))
                if not chunk:
                    return self.reply(400, {"error": "Envio incompleto."})
                body.extend(chunk)
        except TimeoutError:
            return self.reply(408, {"error": "Envio acima do prazo."})
        finally:
            self.request.settimeout(8)
        try:
            mime, buffer, contexto = entrada_receita(body, op)
        except TypeError:
            return self.reply(415, {"error": "Formato incompatível."})
        except OverflowError:
            return self.reply(413, {"error": "Arquivo acima do limite."})
        except (ValueError, binascii.Error, RecursionError):
            return self.reply(422, {"error": "Arquivo ou contexto inválido."})
        del body
        prazo = inicio + RECEITA_TIMEOUT
        prazo_ocr = min(prazo, time.monotonic() + RECEITA_OCR_TIMEOUT)
        try:
            with tempfile.TemporaryDirectory(prefix="receita-") as temp:
                path = Path(temp) / ("entrada" + TYPES[mime])
                path.write_bytes(buffer)
                del buffer
                count = pdf_page_count(path, prazo_ocr) if mime == "application/pdf" else None
                try:
                    pages = extract(path, mime, prazo_ocr, count)
                    digital = campos_estruturados(pages)
                    if digital and not mesma_leitura(digital, read_image(render_page(path, 1, prazo_ocr), prazo_ocr)):
                        pages = []
                except (subprocess.TimeoutExpired, subprocess.CalledProcessError, ValueError):
                    # OCR inconclusivo. A visão recebe o documento inteiro.
                    pages = []
                response = processar(op, path, mime, contexto, pages, prazo)
        except subprocess.TimeoutExpired:
            return self.reply(504, {"error": "A verificação excedeu o prazo."})
        except (ValueError, subprocess.CalledProcessError):
            return self.reply(422, {"error": "Documento inválido ou acima do limite de páginas."})
        except (Indisponivel, OSError):
            return self.reply(502, {"error": "Verificação indisponível."})
        self.reply(200, {**response, "elapsedMs": round((time.monotonic() - inicio) * 1000)})


class Servidor(ThreadingHTTPServer):
    request_queue_size = 12

    def __init__(self, *args):
        super().__init__(*args)
        self.conexoes = threading.BoundedSemaphore(12)

    def process_request(self, request, client_address):
        if not self.conexoes.acquire(blocking=False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.conexoes.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.conexoes.release()

    def handle_error(self, request, client_address):
        # Exceções e entradas de cliente podem conter conteúdo do documento.
        pass


if __name__ == "__main__":
    Servidor(("0.0.0.0", 8080), Handler).serve_forever()
