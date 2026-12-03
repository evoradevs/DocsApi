"""Regras de leitura conservadoras e compatibilidade com o contrato do Sales."""
import re
import subprocess
import time
import unicodedata

from claude import Indisponivel, consultar

MODELO_LOCAL = "local-v1"
CATEGORIAS = {"paciente", "prescritor", "produto", "quantidade", "documento"}
DOSE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(mcg|µg|mg|g|ui|ml)(?:\s*/\s*(?:(\d+(?:[.,]\d+)?)\s*)?(ml|g))?\b", re.I)
REGISTRO = re.compile(r"(CRM[V]?|CRO|CRN|CRF|CREFITO)\s*[- ]?\s*([A-Z]{2})\s*[- :.]*\s*(\d{3,12})\.?", re.I)
CAMPOS = {
    "paciente": r"paciente",
    "prescritor": r"(?:prescritor|médico|medico|dentista)",
    "cpf": r"cpf(?: do paciente)?",
    "produto": r"(?:medicamento|produto)",
    "quantidade": r"quantidade",
}
ROTULOS = [(k, re.compile(prefix + r"\s*:\s*(.+)", re.I)) for k, prefix in CAMPOS.items()]
MSG_NAO_VERIFICOU = "Não foi possível verificar a receita."
MSG_NAO_LEU = "Não foi possível ler a receita — preencha a linha manualmente."


def texto(v, tamanho=150):
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v[:tamanho] if v and v.lower() != "null" else None


def digitos(v):
    return re.sub(r"[^0-9]", "", str(v or "")) or None


def normal(v):
    return " ".join("".join(c for c in unicodedata.normalize("NFD", str(v or ""))
                            if unicodedata.category(c) != "Mn").lower().split())


def inteiro(valor):
    if isinstance(valor, bool):
        return None
    try:
        n = int(valor)
        if 0 < n <= 9007199254740991 and (isinstance(valor, str) or valor == n):
            return n
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def dosagem(valor):
    return tuple((float(a.replace(",", ".")), b.lower().replace("µg", "mcg"),
                  float((c or "1").replace(",", ".")) if d else None, d.lower())
                 for a, b, c, d in DOSE.findall(valor or ""))


def rotulo(valor):
    return normal(re.sub(r"[-–:]+", " ", DOSE.sub("", valor or "")))


def possivel_ocr(valor):
    return rotulo(valor).translate(str.maketrans("01|5", "olls"))


def paciente(dados):
    d = dados if isinstance(dados, dict) else {}
    nascimento = texto(d.get("nascimento"))
    return {"nome": texto(d.get("nome")), "cpf": digitos(d.get("cpf")),
            "nascimento": nascimento if nascimento and re.fullmatch(r"\d{4}-\d{2}-\d{2}", nascimento) else None}


def prescritor(dados):
    d = dados if isinstance(dados, dict) else {}
    conselho, uf = texto(d.get("conselho"), 8), texto(d.get("uf"), 2)
    return {"nome": texto(d.get("nome")), "conselho": conselho.upper() if conselho else None,
            "uf": uf.upper() if uf else None, "numero": digitos(d.get("numero")),
            "especialidade": texto(d.get("especialidade"), 120),
            "telefone": texto(d.get("telefone"), 80)}


def lista_limitada(valor, maximo):
    return valor[:maximo] if isinstance(valor, list) else []


def veredito(op, dados, contexto, uso):
    comum = {"modelo": uso.get("modelo"), "uso": uso}
    if dados is None:
        return {"status": "incerto" if op == "conferir" else "erro",
                "motivo": MSG_NAO_VERIFICOU if op == "conferir" else MSG_NAO_LEU,
                "detalhe": "recusa do modelo", **comum}
    eh_receita = dados.get("eh_receita")
    if op == "extrair":
        permitido = {nome.lower(): nome for nome in contexto}
        itens = []
        if eh_receita is True:
            for i in lista_limitada(dados.get("itens"), 10):
                if not isinstance(i, dict):
                    continue
                rotulo_lido = i.get("produto_da_lista")
                chave = rotulo_lido.strip().lower() if isinstance(rotulo_lido, str) else ""
                itens.append({"texto": texto(i.get("texto"), 200), "produto": permitido.get(chave),
                              "quantidade": inteiro(i.get("quantidade"))})
        pr = prescritor(dados.get("prescritor") if eh_receita is True else None)
        pr.pop("telefone")
        if eh_receita is None:
            raise Indisponivel()
        return {"status": "ok" if eh_receita is True else "nao_receita",
                "paciente": paciente(dados.get("paciente") if eh_receita is True else None),
                "prescritor": pr, "itens": itens, **comum}

    status = dados.get("veredito")
    if eh_receita is False:
        status = "nao_confere"
    elif eh_receita is not True or status not in ("confere", "nao_confere", "incerto"):
        status = "incerto"
    campos = []
    for categoria in lista_limitada(dados.get("problemas"), 10):
        if isinstance(categoria, str) and categoria in CATEGORIAS and categoria not in campos:
            campos.append(categoria)
    pa = paciente(dados.get("paciente_dados"))
    pr = prescritor(dados.get("prescritor_dados"))
    return {"status": status, "ehReceita": eh_receita is not False,
            "problemas": [] if status == "confere" else campos or ["documento"],
            "divergencias": [d for d in (texto(v, 250) for v in lista_limitada(dados.get("divergencias"), 6)) if d],
            "observacao": texto(dados.get("observacao"), 350),
            "lido": {"paciente": texto(dados.get("paciente_lido")), "prescritor": texto(dados.get("prescritor_lido")),
                     "conselho": texto(dados.get("conselho_lido")),
                     "itens": [{"produto": texto(i.get("produto")), "dose": texto(i.get("dose")),
                                "quantidade": inteiro(i.get("quantidade"))}
                               for i in lista_limitada(dados.get("itens_lidos"), 10) if isinstance(i, dict)],
                     "pacienteDados": pa if pa["nome"] else None,
                     "prescritorDados": pr if pr["nome"] else None}, **comum}


def campos_estruturados(pages):
    # Um PDF digital, com uma página e somente campos conhecidos. Qualquer
    # data, item adicional ou texto livre precisa da visão para não sumir.
    if len(pages) != 1 or pages[0].get("source") != "pdf_text":
        return None
    return texto_estruturado(pages[0]["text"])


def texto_estruturado(text):
    linhas = [l.strip() for l in text.splitlines() if l.strip()]
    if not linhas or normal(linhas[0]) not in {"receita", "receita medica", "receituario"}:
        return None
    campos = {}
    for linha in linhas[1:]:
        registro = REGISTRO.fullmatch(linha)
        if registro and "registro" not in campos:
            campos["registro"] = registro.groups()
            continue
        for k, padrao in ROTULOS:
            encontrado = padrao.fullmatch(linha)
            if encontrado and k not in campos:
                campos[k] = encontrado[1]
                break
        else:
            return None
    if not {"paciente", "prescritor", "registro", "produto", "quantidade"}.issubset(campos):
        return None
    for k in ("paciente", "prescritor"):
        if not 3 <= len(campos[k]) <= 150 or not all(c.isalpha() or c in " .'-" for c in campos[k]):
            return None
    quantidade = re.fullmatch(r"(\d{1,6})(?:\s+(?:unidades?|caixas?|frascos?))?", campos["quantidade"], re.I)
    if not quantidade or not inteiro(quantidade[1]) or not dosagem(campos["produto"]):
        return None
    campos["quantidade"] = inteiro(quantidade[1])
    campos["cpf"] = digitos(campos.get("cpf"))
    if campos["cpf"] and len(campos["cpf"]) != 11:
        return None
    return campos


def mesma_leitura(embutido, imagem):
    a, b = embutido, texto_estruturado(imagem)
    if not b:
        return False
    return (all(normal(a[k]) == normal(b[k]) for k in ("paciente", "prescritor", "cpf", "quantidade"))
            and tuple(map(normal, a["registro"])) == tuple(map(normal, b["registro"]))
            and dosagem(a["produto"]) == dosagem(b["produto"])
            and possivel_ocr(a["produto"]) == possivel_ocr(b["produto"]))


def confere_esperado(c, e):
    if any(normal(c[k]) != normal(e.get(k)) for k in ("paciente", "prescritor")):
        return False
    if not inteiro(e.get("quantidade")):
        return False
    conselho, uf, numero = c["registro"]
    return all(not e.get(k) or normal(e[k]) == normal(v)
               for k, v in (("conselho", conselho), ("uf", uf), ("numero", numero), ("cpf", c["cpf"])))


def resultado_local(op, c, produto, contexto, uso):
    conselho, uf, numero = c["registro"]
    pac = {"nome": c["paciente"], "cpf": c["cpf"]}
    pre = {"nome": c["prescritor"], "conselho": conselho, "uf": uf, "numero": numero}
    if op == "extrair":
        dados = {"eh_receita": True, "paciente": pac, "prescritor": pre,
                 "itens": [{"produto_da_lista": produto, "texto": c["produto"], "quantidade": c["quantidade"]}]}
    else:
        suficiente = c["quantidade"] >= inteiro(contexto["quantidade"])
        dados = {"eh_receita": True, "veredito": "confere" if suficiente else "nao_confere",
                 "paciente_lido": c["paciente"], "prescritor_lido": c["prescritor"],
                 "conselho_lido": f"{conselho} {numero}/{uf}", "paciente_dados": pac, "prescritor_dados": pre,
                 "itens_lidos": [{"produto": produto, "dose": " ".join(i[0] for i in DOSE.finditer(produto)),
                                  "quantidade": c["quantidade"]}],
                 "problemas": [] if suficiente else ["quantidade"],
                 "divergencias": [] if suficiente else ["Quantidade prescrita é menor que a do pedido."]}
    return veredito(op, dados, contexto, uso)


def processar(op, path, mime, contexto, pages, prazo, cliente=None):
    cliente = cliente or consultar
    c = campos_estruturados(pages)
    uso_texto = None
    if c and (op == "extrair" or confere_esperado(c, contexto)):
        lista = contexto if op == "extrair" else [contexto.get("produto")]
        dose = dosagem(c["produto"])
        candidatos = [nome for nome in lista if nome and dosagem(nome) == dose]
        exatos = [nome for nome in candidatos if rotulo(nome) == rotulo(c["produto"])]
        if len(exatos) == 1:
            uso = {"modelo": MODELO_LOCAL, "entrada": 0, "saida": 0}
            return {"caminho": "local", "resultado": resultado_local(op, c, exatos[0], contexto, uso)}

        similares = [nome for nome in candidatos if possivel_ocr(nome) == possivel_ocr(c["produto"])]
        if len(similares) == 1 and prazo - time.monotonic() > 1:
            try:
                resposta, uso_texto = cliente("texto", op, {"linha": c["produto"], "candidatos": similares},
                                              min(prazo, time.monotonic() + 7))
                if resposta and type(resposta.get("indice")) is int and resposta["indice"] == 0:
                    return {"caminho": "texto", "resultado": resultado_local(op, c, similares[0], contexto, uso_texto)}
            except (Indisponivel, subprocess.TimeoutExpired):
                pass

    dados, uso = cliente("visao", op, {"path": path, "mime": mime, "contexto": contexto}, prazo)
    resultado = veredito(op, dados, contexto, uso)
    if uso_texto:
        resultado["uso"] = {**uso, **{k: sum(n for n in (uso.get(k), uso_texto.get(k)) if n is not None)
                                     if uso.get(k) is not None or uso_texto.get(k) is not None else None
                                     for k in ("entrada", "saida")}}
    return {"caminho": "visao", "resultado": resultado}
