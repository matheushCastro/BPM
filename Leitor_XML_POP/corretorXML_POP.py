import re
import xml.etree.ElementTree as ET
from pathlib import Path
from docx import Document
from google import genai
from google.genai import types


def extrair_texto_pop(caminho_docx: str | Path) -> str:
    """Extrai parágrafos e tabelas de um documento POP (.docx) em texto estruturado."""
    doc = Document(str(caminho_docx))
    partes: list[str] = []

    for paragrafo in doc.paragraphs:
        texto = paragrafo.text.strip()
        if texto:
            partes.append(texto)

    for indice, tabela in enumerate(doc.tables, start=1):
        partes.append(f"\n--- Tabela {indice} ---")
        for linha in tabela.rows:
            celulas = [
                re.sub(r"\s+", " ", celula.text.strip())
                for celula in linha.cells
            ]
            partes.append(" | ".join(celulas))

    return "\n".join(partes)


def limpar_xml_resposta(texto_resposta: str) -> str:
    """Remove cercas Markdown caso o modelo inclua ```xml ... ``` na resposta."""
    limpo = (texto_resposta or "").strip()
    if limpo.startswith("```"):
        linhas = limpo.splitlines()
        if len(linhas) >= 2:
            limpo = "\n".join(linhas[1:-1]).strip()
    return limpo


def validar_bpmn_xml(xml_str: str) -> ET.Element:
    """
    Valida sintaxe XML e checa integridade básica de IDs e referências cruzadas
    (sourceRef, targetRef, bpmnElement) em um BPMN 2.0 XML.
    """
    raiz = ET.fromstring(xml_str)

    ids_existentes: set[str] = set()
    ids_duplicados: list[str] = []
    referencias: list[tuple[str, str, str]] = []

    atributos_ref = {"sourceRef", "targetRef", "bpmnElement"}

    for elem in raiz.iter():
        elem_id = elem.attrib.get("id")
        if elem_id:
            if elem_id in ids_existentes:
                ids_duplicados.append(elem_id)
            ids_existentes.add(elem_id)

        for attr, valor in elem.attrib.items():
            attr_local = attr.split("}")[-1]
            if attr_local in atributos_ref and valor:
                referencias.append((elem.tag.split("}")[-1], attr_local, valor))

    if ids_duplicados:
        raise ValueError(f"IDs duplicados encontrados no BPMN XML: {ids_duplicados}")

    refs_quebradas = [
        f"{tag}.{attr}='{alvo}'"
        for tag, attr, alvo in referencias
        if alvo not in ids_existentes
    ]
    if refs_quebradas:
        raise ValueError(
            "Referências BPMN quebradas (apontam para ID inexistente): "
            + ", ".join(refs_quebradas)
        )

    return raiz


def construir_prompt_bpmn(texto_pop: str, xml_bruto: str, politica_diagrama: str) -> str:
    """Monta o prompt rigoroso para atualizar ou refazer um BPMN 2.0 XML."""
    return f"""
Você é um especialista em modelagem de processos BPMN 2.0 e transformação de Procedimentos Operacionais Padrão (POPs) em XML BPMN.

Sua tarefa é atualizar ou refazer o BPMN XML de referência com base no TEXTO DO POP fornecido, preservando rigorosamente a estrutura, os namespaces e as referências do XML.

REGRAS OBRIGATÓRIAS:
1. NAMESPACES E CABEÇALHO:
   - Preserve exatamente os mesmos namespaces (xmlns:...), prefixos e atributos raiz do XML de referência (ex.: definitions, targetNamespace, exporter, exporterVersion).
   - Não altere os prefixos existentes nem crie prefixos inconsistentes.

2. IDs E REFERÊNCIAS:
   - Todo elemento relevante deve ter um `id` XML único e válido (sem espaços ou caracteres especiais).
   - Nunca deixe `sourceRef`, `targetRef` ou `bpmnElement` apontando para um `id` inexistente.
   - Quando um elemento existente no XML bruto continuar existindo no POP, mantenha seu `id` original sempre que possível.
   - Todo `sequenceFlow` deve ter `sourceRef` e `targetRef` válidos e consistentes com `incoming` e `outgoing` nos respectivos nós.

3. FLUXO E LÓGICA DO POP:
   - Represente fielmente evento de início (`startEvent`), sequência (`sequenceFlow`), decisões exclusivas/paralelas (`exclusiveGateway`, `parallelGateway`), tarefas (`task`, `userTask`, `serviceTask` conforme o contexto) e evento(s) de fim (`endEvent`).
   - Se houver raias/participantes (`participant`, `laneSet`, `lane`), mantenha a consistência das referências (`flowNodeRef` e `processRef`).

4. DIAGRAMA (BPMNDiagram / BPMNShape / BPMNEdge):
   - Política definida: {politica_diagrama}
   - Preserve os `BPMNShape` e `BPMNEdge` dos elementos que permaneceram inalterados, e garanta que `bpmnElement` aponte para o ID exato do elemento correspondente.

5. SAÍDA:
   - Retorne SOMENTE o código XML BPMN completo e bem formado.
   - Não inclua explicações, comentários fora do XML ou cercas markdown (```).

TEXTO DO POP:
{texto_pop}

XML BPMN DE REFERÊNCIA:
{xml_bruto}
""".strip()


def refazer_bpmn_com_ia(
    texto_pop: str,
    xml_bruto: str,
    modelo: str = "gemini-2.5-flash",
    politica_diagrama: str = (
        "Preserve BPMNShape e BPMNEdge existentes; para nós/fluxos novos ou alterados, "
        "crie/ajuste coordenadas coerentes em dc:Bounds e di:waypoint."
    ),
    max_tentativas: int = 2,
) -> str:
    """Chama o Gemini para gerar/atualizar o BPMN XML e valida o resultado."""
    client = genai.Client()
    prompt_base = construir_prompt_bpmn(texto_pop, xml_bruto, politica_diagrama)
    ultimo_erro: Exception | None = None
    xml_candidato = ""

    for tentativa in range(1, max_tentativas + 1):
        prompt_atual = prompt_base
        if ultimo_erro is not None:
            prompt_atual += (
                f"\n\nCORREÇÃO OBRIGATÓRIA (tentativa {tentativa}):\n"
                f"A versão anterior falhou na validação com o erro:\n{ultimo_erro}\n"
                "Corrija esse problema e retorne apenas o XML BPMN válido."
            )

        response = client.models.generate_content(
            model=modelo,
            contents=prompt_atual,
            config=types.GenerateContentConfig(
                temperature=0.1,
            ),
        )

        xml_candidato = limpar_xml_resposta(response.text or "")

        try:
            validar_bpmn_xml(xml_candidato)
            return xml_candidato
        except Exception as exc:
            ultimo_erro = exc

    raise RuntimeError(
        f"Falha ao gerar BPMN XML válido após {max_tentativas} tentativas. "
        f"Último erro: {ultimo_erro}"
    )


def processar_pop_para_bpmn(
    caminho_docx: str | Path,
    caminho_xml_bruto: str | Path,
    caminho_xml_saida: str | Path,
    modelo: str = "gemini-2.5-flash",
) -> None:
    """Pipeline completo: lê .docx + XML bruto, gera com IA, valida e salva."""
    texto_pop = extrair_texto_pop(caminho_docx)
    xml_bruto = Path(caminho_xml_bruto).read_text(encoding="utf-8")

    # Valida também o XML de entrada antes de enviar
    validar_bpmn_xml(xml_bruto)

    xml_atualizado = refazer_bpmn_com_ia(
        texto_pop=texto_pop,
        xml_bruto=xml_bruto,
        modelo=modelo,
    )

    saida = Path(caminho_xml_saida)
    saida.parent.mkdir(parents=True, exist_ok=True)
    saida.write_text(xml_atualizado, encoding="utf-8")


if __name__ == "__main__":
    processar_pop_para_bpmn(
        caminho_docx="pop_exemplo.docx",
        caminho_xml_bruto="processo_antigo.bpmn",
        caminho_xml_saida="processo_atualizado.bpmn",
        modelo="gemini-2.5-flash",
    )
    print("BPMN XML gerado e validado com sucesso.")