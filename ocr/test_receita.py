import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from receita import processar

ESPERADO = dict(paciente="Paciente Ficticio", prescritor="Prescritor Ficticio",
                conselho="CRM", numero="123456", uf="SP", produto="Produto Alfa 10 mg", quantidade=1)
TEXTO = """Receita
Paciente: Paciente Ficticio
Prescritor: Prescritor Ficticio
CRM-SP 123456
Medicamento: Produto Alfa 10 mg
Quantidade: 2"""


class ReceitaTest(unittest.TestCase):
    def avaliar(self, texto=TEXTO, op="conferir", causa="pdf_text", cliente=None, contexto=None):
        return processar(op, Path("teste.pdf"), "application/pdf", contexto or ESPERADO,
                         [{"page": 1, "source": causa, "text": texto}],
                         time.monotonic() + 2, cliente)

    def test_local_preserva_dispensacao_parcial(self):
        retorno = self.avaliar(cliente=lambda *args: self.fail("Chamou Claude"))
        self.assertEqual((retorno["caminho"], retorno["resultado"]["status"]), ("local", "confere"))
        self.assertEqual(retorno["resultado"]["uso"]["entrada"], 0)

    def test_texto_envia_so_rotulo_e_opcoes(self):
        def cliente(modo, op, dados, prazo):
            self.assertEqual(modo, "texto")
            self.assertEqual(dados["candidatos"], ["Produto Alfa 10 mg"])
            self.assertNotIn("Paciente", str(dados))
            return {"indice": 0}, {"entrada": 20, "saida": 4, "modelo": "simulado"}
        retorno = self.avaliar(TEXTO.replace("Alfa", "A1fa"), cliente=cliente)
        self.assertEqual((retorno["caminho"], retorno["resultado"]["status"]), ("texto", "confere"))

    def test_imagem_quando_campos_criticos_faltam(self):
        def cliente(modo, op, dados, prazo):
            self.assertEqual(modo, "visao")
            self.assertEqual(dados["path"], Path("teste.pdf"))
            return {"eh_receita": True, "veredito": "incerto"}, {"entrada": 70, "saida": 7}
        retorno = self.avaliar("indecifrável", causa="ocr", cliente=cliente)
        self.assertEqual((retorno["caminho"], retorno["resultado"]["status"]), ("visao", "incerto"))

    def test_documento_que_nao_e_receita_nunca_confere(self):
        retorno = self.avaliar("Nota fiscal", cliente=lambda *args: ({"eh_receita": False, "veredito": "confere"}, {}))
        self.assertEqual(retorno["resultado"]["status"], "nao_confere")
        self.assertFalse(retorno["resultado"]["ehReceita"])

    def test_extracao_restringe_catalogo(self):
        retorno = self.avaliar("formato livre", op="extrair", contexto=["Produto Alfa 10 mg"],
                               cliente=lambda *args: ({"eh_receita": True,
                                                       "itens": [{"produto_da_lista": "Outro", "quantidade": 2}]}, {}))
        self.assertIsNone(retorno["resultado"]["itens"][0]["produto"])


    def test_catalogo_com_nome_longo_preserva_correspondencia(self):
        nome = "Produto " + "A" * 155
        self.assertEqual(len(nome), 163)
        retorno = self.avaliar("formato livre", op="extrair", contexto=[nome],
                               cliente=lambda *args: ({"eh_receita": True,
                                                       "itens": [{"produto_da_lista": nome.lower(), "quantidade": 2}]}, {}))
        self.assertEqual(retorno["resultado"]["itens"][0]["produto"], nome)

import base64
import json
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fixtures import pdf
from service import Handler, PROCESSAMENTO, Servidor


@contextmanager
def servidor():
    with Servidor(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def http(url, op="conferir", token="token-sintetico", documento=None, mime="application/pdf"):
    body = {"mime": mime,
            "arquivo": base64.b64encode(documento or pdf([TEXTO.splitlines()])).decode(),
            "esperado": ESPERADO, "produtos": ["Produto Alfa 10 mg"]}
    req = Request(url + "/v1/receitas/" + op, data=json.dumps(body).encode(),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    with urlopen(req, timeout=6) as response:
        assert response.headers["Cache-Control"] == "no-store"
        return json.load(response)


@patch.dict("os.environ", {"DOCSAPI_TOKEN": "token-sintetico"})
class ReceitaHTTPTest(unittest.TestCase):
    @patch("service.pdf_page_count", return_value=1)
    @patch("service.extract", return_value=[{"page": 1, "source": "ocr", "text": ""}])
    @patch("receita.consultar")
    def test_recusa_documento_invalido_e_limpeza(self, consultar, extrair, _):
        consultar.return_value = None, {"modelo": "simulado", "entrada": 30, "saida": 1}
        with servidor() as url:
            self.assertEqual(http(url)["resultado"]["status"], "incerto")
            self.assertEqual(http(url, op="extrair")["resultado"]["status"], "erro")
            self.assertFalse(extrair.call_args.args[0].exists())
            with self.assertRaises(HTTPError) as err:
                http(url, documento=b"arquivo sintetico")
            self.assertEqual(err.exception.code, 422)
            self.assertEqual(consultar.call_count, 2)

    @patch("service.pdf_page_count", return_value=1)
    @patch("service.extract", return_value=[])
    @patch("receita.consultar", side_effect=subprocess.TimeoutExpired("simulado", 0))
    def test_token_invalido_e_timeout(self, consultar, *_):
        with servidor() as url:
            with self.assertRaises(HTTPError) as err:
                http(url, token="invalido")
            self.assertEqual(err.exception.code, 401)
            consultar.assert_not_called()
            with self.assertRaises(HTTPError) as err:
                http(url)
            self.assertEqual(err.exception.code, 504)
            consultar.assert_called_once()

    def test_ocupado_recusa_ocr_mas_preserva_healthcheck(self):
        with servidor() as url, PROCESSAMENTO:
            with self.assertRaises(HTTPError) as err:
                http(url)
            self.assertEqual(err.exception.code, 503)
            req = Request(url + "/healthz", headers={"Authorization": "Bearer token-sintetico"})
            with urlopen(req, timeout=3) as response:
                self.assertTrue(json.load(response)["ok"])

    @patch("service.pdf_page_count", side_effect=ValueError("conteúdo sintético que não pode sair"))
    def test_limite_pdf_e_erro_generico(self, _):
        with servidor() as url, self.assertRaises(HTTPError) as err:
            http(url)
        self.assertEqual(err.exception.code, 422)
        self.assertNotIn("conteúdo", err.exception.read().decode())

    @patch("service.pdf_page_count", return_value=1)
    @patch("service.extract", return_value=[{"page": 1, "source": "pdf_text", "text": TEXTO}])
    @patch("service.render_page", return_value=Path("render.png"))
    @patch("service.read_image", return_value=TEXTO.replace("Paciente Ficticio", "Outro Paciente"))
    @patch("receita.consultar", return_value=({"eh_receita": True, "veredito": "incerto"}, {"entrada": 10, "saida": 2}))
    def test_texto_embutido_divergente_da_imagem_exige_visao(self, consultar, *_):
        with servidor() as url:
            r = http(url)
        self.assertEqual(r["caminho"], "visao")
        self.assertEqual(r["resultado"]["status"], "incerto")
        consultar.assert_called_once()
