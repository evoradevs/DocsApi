"""Compara saídas de referência da visão simulada com o pipeline HTTP novo."""
import json
import time
from unittest.mock import patch

from fixtures import IDENTIDADE, ITEM, pdf, raster
from test_receita import http, servidor


def modelo_simulado(caminho, op, dados, prazo):
    uso = {"modelo": "visao-simulada", "entrada": 100, "saida": 20}
    if caminho == "texto":
        return {"indice": 0}, {"modelo": "texto-simulado", "entrada": 20, "saida": 3}
    if MODELO_RESPOSTA == "nao_receita":
        return {"eh_receita": False, "veredito": "nao_confere"}, uso
    if MODELO_RESPOSTA == "incerto":
        return {"eh_receita": True, "veredito": "incerto", "problemas": ["paciente"]}, uso
    paciente = {"nome": "Paciente Ficticio"}
    prescritor = {"nome": "Prescritor Ficticio", "conselho": "CRM", "uf": "SP", "numero": "123456"}
    if op == "extrair":
        return {"eh_receita": True, "paciente": paciente, "prescritor": prescritor,
                "itens": [{"texto": "Produto Alfa 10 mg", "produto_da_lista": "Produto Alfa 10 mg",
                           "quantidade": 2}]}, uso
    return {"eh_receita": True, "veredito": "confere", "paciente_dados": paciente,
            "prescritor_dados": prescritor}, uso


def comparar():
    global MODELO_RESPOSTA
    native = pdf([["Receita"] + IDENTIDADE + ITEM])
    ambigua = pdf([["Receita"] + IDENTIDADE + [ITEM[0].replace("Alfa", "A1fa"), ITEM[1]]])
    manuscrita = raster(pdf([["Receita", "Paciente: Paci?nte"] + IDENTIDADE[1:] + ITEM[:1]], italic=True))
    casos = [
        ("impresso", "conferir", native, "confere", "application/pdf", "local"),
        ("impresso", "extrair", native, "ok", "application/pdf", "local"),
        ("rotulo_ambiguo", "conferir", ambigua, "confere", "application/pdf", "texto"),
        ("foto_ilegivel_simulada", "conferir", manuscrita, "incerto", "image/png", "visao"),
        ("varias_paginas", "conferir", pdf([["Receita"] + IDENTIDADE, ITEM]), "confere", "application/pdf", "visao"),
        ("nao_receita", "extrair", pdf([["NOTA FISCAL"]]), "nao_receita", "application/pdf", "visao"),
    ]
    with patch.dict("os.environ", {"DOCSAPI_TOKEN": "token-sintetico"}), patch("receita.consultar", modelo_simulado), servidor() as url:
        for nome, op, arquivo, esperado, mime, caminho in casos:
            MODELO_RESPOSTA = esperado
            refere, uso = modelo_simulado("visao", op, {}, 0)
            anterior = ("nao_receita" if refere["eh_receita"] is False else "ok") if op == "extrair" else refere["veredito"]
            inicio = time.perf_counter()
            novo = http(url, op=op, documento=arquivo, mime=mime)
            r = novo["resultado"]
            print(json.dumps({"caso": nome, "operacao": op, "anterior": anterior, "novo": r["status"],
                              "caminho": novo["caminho"], "tokens_anterior": uso["entrada"] + uso["saida"],
                              "tokens_novo": r["uso"]["entrada"] + r["uso"]["saida"],
                              "ms_local": round((time.perf_counter() - inicio) * 1000)}))
            assert anterior == r["status"] == esperado
            assert novo["caminho"] == caminho
            if r["status"] == "ok":
                assert r["itens"][0]["produto"] == refere["itens"][0]["produto_da_lista"]
                assert r["itens"][0]["quantidade"] == refere["itens"][0]["quantidade"]
                assert r["paciente"]["nome"] == refere["paciente"]["nome"]
                assert r["prescritor"]["numero"] == refere["prescritor"]["numero"]


if __name__ == "__main__":
    comparar()
