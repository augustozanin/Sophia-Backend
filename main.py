"""
Sophia — API (cadastro + transcrição).
Em produção tudo usa a OpenAI (OPENAI_API_KEY): transcrição (whisper-1), revisão, análise,
chat e minutas. A Groq e o faster-whisper local só entram fora da Vercel, para testar na
máquina sem a chave da OpenAI.
"""

import asyncio
import io
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt
import certifi
import httpx
from bson import ObjectId
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel
from pymongo.errors import ServerSelectionTimeoutError

from analise.areas import AREAS_JURIDICAS
from analise.document_utils import extract_text
from analise.llm_providers import LLMError, descricao_da_ia, provider_do_servidor
from analise.router import criar_router as criar_router_analise
from analise.storage import Armazenamento
from login_google import LoginGoogleIndisponivel, TokenGoogleInvalido, verificar_credencial
from prazos.router import criar_router as criar_router_prazos
from prazos.storage import ArmazenamentoPrazos
from seguranca import Limitador, ProtecaoDaApi, origens_cors, protecao_ligada, resposta_429

PASTA_BACK = Path(__file__).resolve().parent
# override: o .env do backend vale mesmo se a variável já chegou vazia no processo.
load_dotenv(PASTA_BACK / ".env", override=True)
load_dotenv(PASTA_BACK.parent / ".env.local")
load_dotenv(PASTA_BACK.parent / ".env")

log = logging.getLogger("sophia")

app = FastAPI(title="Sophia — API")

# O navegador não chama este backend direto (só o servidor do Next): nenhuma origem é aceita,
# salvo as listadas em SOPHIA_CORS_ORIGENS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=origens_cors(),
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type"],
)

MONGODB_URI = os.getenv("MONGODB_URI")
mongo_client = (
    AsyncIOMotorClient(
        MONGODB_URI,
        tlsCAFile=certifi.where(),
        serverSelectionTimeoutMS=8000,
    )
    if MONGODB_URI
    else None
)
mongo_db = mongo_client["sophia-data"] if mongo_client else None
MENSAGEM_BANCO_INDISPONIVEL = (
    "Não foi possível conectar ao banco de dados. "
    "No MongoDB Atlas, em Network Access, libere o IP desta máquina e tente de novo."
)
users_collection = mongo_db["users"] if mongo_db is not None else None
case_collection = mongo_db["case"] if mongo_db is not None else None
# Análises, chat e minutas (módulo `analise`), cada um na sua coleção. Relatos e documentos ficam só em `case`.
armazenamento_ia = Armazenamento(mongo_db) if mongo_db is not None else None
# Acompanhamento de prazos (módulo `prazos`): monitoramentos, intimações do DJEN e prazos.
armazenamento_prazos = ArmazenamentoPrazos(mongo_db) if mongo_db is not None else None
# Chave entre o Next e o backend + limite de uso por rota (seguranca.py).
limitador = Limitador(mongo_db)
app.add_middleware(ProtecaoDaApi, limitador=lambda: limitador)
if not protecao_ligada():
    log.warning("SOPHIA_API_SECRET não definida: o backend aceita chamadas sem a chave do Next.")
USERS_FILE = PASTA_BACK / "data" / "users.json"
CASES_FILE = PASTA_BACK / "data" / "cases.json"
STATUS_CASO = {"gravacao_pendente", "em_analise", "concluido"}
PASTAS_CASO = {"ativo", "arquivo"}
# As 12 áreas vêm do catálogo do módulo `analise` (cada uma com orientação própria na IA).
FUSO = timezone(timedelta(hours=-3))


def agora_iso() -> str:
    # Horário de Brasília em formato limpo (ex.: 2026-10-20T17:25:00).
    return datetime.now(FUSO).strftime("%Y-%m-%dT%H:%M:%S")


def _banco_indisponivel(exc: BaseException) -> bool:
    if isinstance(exc, ServerSelectionTimeoutError):
        return True
    texto = str(exc).lower()
    return "serverselectiontimeout" in texto or (
        "timed out" in texto and "replica" in texto
    )

MODEL_SIZE = "small"
_whisper = None
OVERLAP_SECONDS = 1.0
SALVAR_AUDIO_DEBUG = False
PASTA_DEBUG = str(PASTA_BACK / "debug_audio")
# Transcrição do áudio pela OpenAI (a mesma conta da análise, do chat e das minutas).
# whisper-1 transcreve o áudio inteiro. Os gpt-4o-transcribe e gpt-4o-mini-transcribe cortam a
# saída (~2 mil tokens): num teste de 16 min pararam em 80% do áudio, sem avisar. Por isso o
# padrão é o whisper-1; SOPHIA_MODELO_TRANSCRICAO troca o modelo.
OPENAI_TRANSCRICAO_URL = "https://api.openai.com/v1/audio/transcriptions"
MODELO_TRANSCRICAO_OPENAI = os.getenv("SOPHIA_MODELO_TRANSCRICAO", "whisper-1")
# Groq: só fora da Vercel, para testar na máquina sem a chave da OpenAI. Em produção, nunca.
GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_WHISPER_MODELO = os.getenv("SOPHIA_WHISPER_MODEL", "whisper-large-v3-turbo")
# Limite de arquivo das duas APIs.
LIMITE_AUDIO = 25 * 1024 * 1024


def em_producao() -> bool:
    return bool(os.getenv("VERCEL"))


def chave_openai() -> str:
    return os.getenv("OPENAI_API_KEY", "").strip()


def chave_groq() -> str:
    return os.getenv("GROQ_API_KEY", "").strip()


def servico_de_transcricao() -> str:
    """openai | groq (só fora da Vercel) | local (faster-whisper, só fora da Vercel) | "" (nenhum)."""
    if chave_openai():
        return "openai"
    if em_producao():
        return ""
    return "groq" if chave_groq() else "local"


class TranscricaoErro(Exception):
    def __init__(self, mensagem: str, status: int = 502):
        super().__init__(mensagem)
        self.status = status


def _garantir_compat_av() -> None:
    """Versões novas do PyAV (av>=16) removeram o argumento ``metadata_errors``
    de ``av.open``, mas o faster-whisper ainda o envia ao decodificar o áudio.
    Envolvemos ``av.open`` para descartar esse argumento quando ele não existir,
    evitando o erro 500 na transcrição."""
    import av

    if getattr(av.open, "_sophia_compat", False):
        return

    _open_original = av.open

    def open_compat(*args, **kwargs):
        try:
            return _open_original(*args, **kwargs)
        except TypeError:
            kwargs.pop("metadata_errors", None)
            return _open_original(*args, **kwargs)

    open_compat._sophia_compat = True
    av.open = open_compat


def obter_whisper():
    """Carrega o modelo só quando alguém transcreve — o cadastro não depende disso."""
    global _whisper
    if _whisper is None:
        try:
            _garantir_compat_av()
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise TranscricaoErro(
                "Transcrição local indisponível. Configure OPENAI_API_KEY ou instale faster-whisper.",
                503,
            ) from e

        _whisper = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
    return _whisper


def transcrever_bloco(audio_bytes: bytes) -> str:
    if SALVAR_AUDIO_DEBUG:
        os.makedirs(PASTA_DEBUG, exist_ok=True)
        nome_arquivo = os.path.join(PASTA_DEBUG, f"bloco_{time.time():.0f}.wav")
        with open(nome_arquivo, "wb") as f:
            f.write(audio_bytes)
        print(f"[debug] áudio salvo em: {nome_arquivo}")

    audio_buffer = io.BytesIO(audio_bytes)
    segments, info = obter_whisper().transcribe(
        audio_buffer,
        language="pt",
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
        word_timestamps=True,
    )
    segments = list(segments)

    palavras = []
    for seg in segments:
        if not seg.words:
            continue
        for w in seg.words:
            if w.start >= OVERLAP_SECONDS - 0.05:
                palavras.append(w.word)

    texto = "".join(palavras).strip()
    print(
        f"[debug] bytes_recebidos={len(audio_bytes)} "
        f"duracao_audio={info.duration:.2f}s "
        f"idioma_detectado={info.language} "
        f"confianca_idioma={info.language_probability:.2f} "
        f"n_segmentos={len(segments)} "
        f"texto={texto!r}"
    )
    return texto


def transcrever_audio_completo_sync(audio_bytes: bytes) -> str:
    if SALVAR_AUDIO_DEBUG:
        os.makedirs(PASTA_DEBUG, exist_ok=True)
        nome_arquivo = os.path.join(PASTA_DEBUG, f"completo_{time.time():.0f}.webm")
        with open(nome_arquivo, "wb") as f:
            f.write(audio_bytes)
        print(f"[debug] áudio completo salvo em: {nome_arquivo}")

    audio_buffer = io.BytesIO(audio_bytes)
    segments, info = obter_whisper().transcribe(
        audio_buffer,
        language="pt",
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
    )
    segments = list(segments)
    texto = " ".join(seg.text.strip() for seg in segments).strip()
    print(
        f"[debug] TRANSCRIÇÃO COMPLETA: "
        f"duracao_audio={info.duration:.2f}s "
        f"idioma_detectado={info.language} "
        f"n_segmentos={len(segments)} "
        f"tamanho_texto={len(texto)} caracteres"
    )
    return texto


async def transcrever_via_openai(audio_bytes: bytes, nome_arquivo: str) -> str:
    return await _transcrever_por_api(
        OPENAI_TRANSCRICAO_URL, chave_openai(), MODELO_TRANSCRICAO_OPENAI, "a OpenAI",
        audio_bytes, nome_arquivo,
    )


async def transcrever_via_groq(audio_bytes: bytes, nome_arquivo: str) -> str:
    return await _transcrever_por_api(
        GROQ_TRANSCRIBE_URL, chave_groq(), GROQ_WHISPER_MODELO, "a Groq", audio_bytes, nome_arquivo
    )


async def _transcrever_por_api(
    url: str, chave: str, modelo: str, servico: str, audio_bytes: bytes, nome_arquivo: str
) -> str:
    """API de transcrição no formato da OpenAI (a Groq usa o mesmo), com 3 tentativas no 429."""
    if not chave:
        raise TranscricaoErro(f"Chave de {servico} ausente no servidor.", 503)
    if len(audio_bytes) > LIMITE_AUDIO:
        raise TranscricaoErro(
            "O áudio passou de 25 MB. Finalize a gravação em trechos menores.",
            413,
        )

    headers = {"Authorization": f"Bearer {chave}"}
    data = {
        "model": modelo,
        "language": "pt",
        "response_format": "json",
    }
    tipo = "application/octet-stream"
    nome = nome_arquivo.lower()
    if nome.endswith(".wav"):
        tipo = "audio/wav"
    elif nome.endswith(".mp3"):
        tipo = "audio/mpeg"
    elif nome.endswith(".webm"):
        tipo = "audio/webm"
    elif nome.endswith(".ogg"):
        tipo = "audio/ogg"
    elif nome.endswith(".m4a"):
        tipo = "audio/mp4"
    # Uma reunião de 16 min levou ~40 s no whisper-1; a folga cobre reuniões longas.
    async with httpx.AsyncClient(timeout=280.0) as client:
        for tentativa in range(3):
            files = {"file": (nome_arquivo, audio_bytes, tipo)}
            try:
                resposta = await client.post(url, headers=headers, files=files, data=data)
            except httpx.HTTPError as exc:
                log.error("transcrição: falha de rede com %s: %s", servico, exc)
                raise TranscricaoErro(f"Falha ao falar com {servico}. Tente de novo.") from exc
            if resposta.status_code == 429 and tentativa < 2:
                espera = 1.5
                try:
                    espera = min(float(resposta.headers.get("retry-after", "")) + 0.5, 20.0)
                except ValueError:
                    pass
                await asyncio.sleep(espera)
                continue
            if resposta.status_code != 200:
                # O corpo do erro do provedor pode citar a conta ou parte da chave: só no log.
                log.error("transcrição: %s respondeu %s: %s", servico, resposta.status_code, resposta.text[:300])
                raise TranscricaoErro(
                    f"A transcrição ({servico}) falhou (status {resposta.status_code}). Tente de novo."
                )
            return (resposta.json().get("text") or "").strip()
    raise TranscricaoErro(f"{servico[0].upper()}{servico[1:]} atingiu o limite de uso. Tente de novo em instantes.")


async def transcrever_audio(audio_bytes: bytes, nome_arquivo: str = "gravacao.webm") -> str:
    servico = servico_de_transcricao()
    if servico == "openai":
        return await transcrever_via_openai(audio_bytes, nome_arquivo)
    if servico == "groq":
        return await transcrever_via_groq(audio_bytes, nome_arquivo)
    if servico == "local":
        return await asyncio.to_thread(transcrever_audio_completo_sync, audio_bytes)
    raise TranscricaoErro(
        "Em produção a transcrição usa a OpenAI. Configure OPENAI_API_KEY na Vercel.",
        503,
    )


@app.get("/")
async def raiz():
    return {"servico": "Sophia API", "health": "/health", "docs": "/docs"}


@app.get("/health")
async def health():
    mongo_status = "arquivo local (cole a MONGODB_URI do Atlas em backend/.env)"
    if mongo_client is not None:
        try:
            await mongo_client.admin.command("ping")
            mongo_status = "conectado"
        except Exception:  # noqa: BLE001
            # Rota pública: o detalhe (host do banco, motivo) vai só para o log.
            log.exception("health: MongoDB sem resposta")
            mongo_status = "erro"

    return {
        "status": "ok",
        "mongodb": mongo_status,
        # "desligada" = falta SOPHIA_API_SECRET: qualquer um que achar a URL chama a API direto.
        "protecao_api": "ligada" if protecao_ligada() else "desligada",
        "transcricao": {
            "openai": f"openai ({MODELO_TRANSCRICAO_OPENAI})",
            "groq": f"groq ({GROQ_WHISPER_MODELO}, só fora da Vercel)",
            "local": "whisper local",
        }.get(servico_de_transcricao(), "indisponível (sem OPENAI_API_KEY)"),
        # Provedor e modelo da análise, do chat, das peças e da revisão (sem a chave).
        "ia": descricao_da_ia(),
    }


@app.post("/transcribe")
async def transcrever_audio_completo(audio: UploadFile = File(...)):
    audio_bytes = await audio.read()
    nome = audio.filename or "gravacao.webm"
    try:
        texto = await transcrever_audio(audio_bytes, nome)
    except TranscricaoErro as exc:
        return JSONResponse({"erro": str(exc)}, status_code=exc.status)
    return {"text": texto}


PROMPT_REVISAO = """Você está revisando a transcrição de uma entrevista jurídica \
entre um advogado e seu cliente, gerada por um sistema de reconhecimento de voz.

Sua única tarefa é corrigir erros PROVÁVEIS DE TRANSCRIÇÃO — palavras que soam \
parecido foneticamente com o que provavelmente foi dito, mas que não fazem \
sentido no contexto (ex: "tese de dano moral" transcrito errado como "tese \
de dano mural").

Regras estritas:
- NÃO resuma, NÃO reescreva o estilo, NÃO corrija gramática coloquial normal \
de fala.
- NÃO adicione informação nenhuma que não esteja no texto original.
- NÃO remova nada, mesmo que pareça irrelevante.
- Se não tiver certeza se algo é erro de transcrição, MANTENHA como está \
(prefira não mexer a inventar uma correção errada).
- Responda APENAS com o texto corrigido, sem comentários, sem explicações, \
sem aspas ao redor.

Texto a revisar:
"""


class RevisarTextoRequest(BaseModel):
    texto: str


class CadastroRequest(BaseModel):
    nome: str
    email: str
    senha: str


class EntrarRequest(BaseModel):
    email: str
    senha: str


class EntrarGoogleRequest(BaseModel):
    # `credencial` é o ID token do botão do Google; `nonce` é o valor bruto do cookie httpOnly do Next.
    credencial: str
    nonce: str


class VincularGoogleRequest(EntrarGoogleRequest):
    senha: str


class CartaoAssinatura(BaseModel):
    brand: str = ""
    last4: str = ""
    expiry: str = ""
    holder_name: str = ""


class TrocaPlanoRequest(BaseModel):
    # user_id vem do cookie assinado, lido pela rota /api/assinatura/plano do Next.
    user_id: str
    plan_id: str


class CancelarContaRequest(BaseModel):
    # user_id vem do cookie assinado, lido pela rota /api/conta/cancelar do Next.
    user_id: str


class AceiteTermosRequest(BaseModel):
    # user_id vem do cookie assinado, lido pela rota /api/conta/termos do Next.
    user_id: str


# Teto de um relato (transcrição ou texto escrito): ~4 horas de fala. Acima disso é abuso.
LIMITE_TEXTO_RELATO = 300_000


def erro_interno(mensagem: str, exc: BaseException) -> JSONResponse:
    """500 sem o detalhe da exceção na resposta (ele vai para o log): não entrega pistas do banco
    ou do código para quem está sondando a API."""
    log.error("%s: %s", mensagem, exc, exc_info=exc)
    return JSONResponse({"erro": mensagem}, status_code=500)


# Mude quando o texto das cláusulas mudar: quem aceitou outra versão vê os termos de novo.
VERSAO_TERMOS = "2026-10"


class AssinaturaRequest(BaseModel):
    # user_id vem do cookie assinado, lido pela rota /api/assinatura do Next.
    user_id: str
    plan_id: str
    card: CartaoAssinatura


# Valores em centavos. O preço é sempre calculado aqui, nunca aceito do front.
PRECO_PLATAFORMA = 15000
PRECO_PLANOS = {"basico": 10000, "intermediario": 25000, "pro": 60000}
NOME_PLANOS = {"basico": "Básico", "intermediario": "Intermediário", "pro": "Pro"}


@app.post("/revisar-transcricao")
async def revisar_transcricao(payload: RevisarTextoRequest):
    if not payload.texto.strip():
        return {"texto_revisado": payload.texto}
    if len(payload.texto) > LIMITE_TEXTO_RELATO:
        return JSONResponse({"erro": "O texto é grande demais para revisar."}, status_code=413)

    # Sempre o mesmo provedor e modelo da análise (em produção, o GPT da OpenAI).
    try:
        ia = provider_do_servidor()
        revisado = await asyncio.to_thread(ia.generate, PROMPT_REVISAO, payload.texto, False, False)
    except LLMError as exc:
        return {"erro": str(exc)}
    return {"texto_revisado": revisado.strip() or payload.texto}


def usuario_publico(documento: dict) -> dict:
    return {
        "_id": documento["_id"],
        "name": documento.get("name") or "",
        "email": documento.get("email") or "",
        # Contas sem o campo ainda não pagaram a assinatura.
        "account_status": documento.get("account_status") or "pagamento_pendente",
        "created_at": documento.get("created_at") or "",
        # Ausente nas contas antigas: segue ativa. false = pediu cancelamento.
        "account_active": documento.get("account_active") is not False,
        "subscription": _resumo_assinatura_publico(documento.get("subscription")),
        # Só vale o aceite da versão atual dos termos.
        "terms_accepted_at": (
            documento.get("terms_accepted_at")
            if documento.get("terms_version") == VERSAO_TERMOS
            else None
        ),
    }


def _resumo_assinatura_publico(resumo: dict | None) -> dict | None:
    """Plano e cartão para exibir na conta; o valor fica de fora de propósito."""
    if not resumo:
        return None
    return {
        "plan_id": resumo.get("plan_id") or "",
        "plan_name": resumo.get("plan_name") or "",
        "card": resumo.get("card") or {},
    }


def _ler_users_arquivo() -> list[dict]:
    if not USERS_FILE.exists():
        return []
    return json.loads(USERS_FILE.read_text(encoding="utf-8"))


def _gravar_users_arquivo(lista: list[dict]) -> None:
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.write_text(json.dumps(lista, indent=2, ensure_ascii=False), encoding="utf-8")


def _ler_cases_arquivo() -> list[dict]:
    if not CASES_FILE.exists():
        return []
    return json.loads(CASES_FILE.read_text(encoding="utf-8"))


def _gravar_cases_arquivo(lista: list[dict]) -> None:
    CASES_FILE.parent.mkdir(parents=True, exist_ok=True)
    CASES_FILE.write_text(json.dumps(lista, indent=2, ensure_ascii=False), encoding="utf-8")


def _id_do_caso(documento: dict) -> str:
    caso_id = str(documento.get("caso_id") or "").strip()
    if caso_id:
        return caso_id
    return str(documento.get("_id") or "")


def _mesmo_caso(documento: dict, caso_id: str) -> bool:
    return _id_do_caso(documento) == caso_id or str(documento.get("_id") or "") == caso_id


ORIGENS_TRANSCRIPT = {"audio", "manual"}


def _entradas_transcript(documento: dict) -> list[dict]:
    """`transcript` do caso como lista. Casos antigos guardam um objeto único: vira lista de um item."""
    bruto = documento.get("transcript")
    if isinstance(bruto, dict):
        bruto = [bruto]
    if not isinstance(bruto, list):
        return []
    return [item for item in bruto if isinstance(item, dict) and str(item.get("text") or "").strip()]


def _caso_publico(documento: dict) -> dict:
    texto = " ".join(str(item.get("text") or "").strip() for item in _entradas_transcript(documento))
    status = documento.get("status")
    if status not in STATUS_CASO:
        status = "em_analise" if texto else "gravacao_pendente"
    pasta = documento.get("folder") if documento.get("folder") in PASTAS_CASO else "ativo"
    return {
        "_id": _id_do_caso(documento),
        "title": str(documento.get("title") or "").strip() or "Caso sem título",
        "client_name": documento.get("client_name") or "",
        "legal_area": documento.get("legal_area") or None,
        "status": status,
        "folder": pasta,
        "updated_at": documento.get("updated_at") or documento.get("created_at") or "",
    }


def _caso_id_valido(caso_id: str) -> bool:
    return bool(caso_id) and len(caso_id) <= 120 and all(c.isalnum() or c in "-_" for c in caso_id)


@app.post("/cadastro")
async def cadastro(payload: CadastroRequest):
    """Cria um documento na collection users (UUID, email, bcrypt, created_at)."""
    nome = payload.nome.strip()
    email = payload.email.strip().lower()
    senha = payload.senha
    if not nome:
        return JSONResponse({"erro": "Informe o nome completo."}, status_code=400)
    if not email or "@" not in email:
        return JSONResponse({"erro": "Informe um email válido."}, status_code=400)
    if len(senha) < 8:
        return JSONResponse(
            {"erro": "A senha deve ter pelo menos 8 caracteres."},
            status_code=400,
        )
    if len(senha.encode("utf-8")) > LIMITE_BCRYPT:
        return JSONResponse({"erro": "A senha pode ter no máximo 72 caracteres."}, status_code=400)

    try:
        if users_collection is not None:
            existente = await users_collection.find_one({"email": email})
        else:
            existente = next((u for u in _ler_users_arquivo() if u.get("email") == email), None)
    except Exception as exc:  # noqa: BLE001
        if _banco_indisponivel(exc):
            return JSONResponse({"erro": MENSAGEM_BANCO_INDISPONIVEL}, status_code=503)
        raise
    if existente:
        if existente.get("google_sub") and not existente.get("password_hash"):
            return JSONResponse(
                {"erro": "Já existe uma conta com este email. Entre com o Google."}, status_code=400
            )
        return JSONResponse({"erro": "Já existe uma conta com este email."}, status_code=400)

    user_id = str(uuid.uuid4())
    password_hash = bcrypt.hashpw(senha.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    documento = {
        "_id": user_id,
        "name": nome,
        "email": email,
        "password_hash": password_hash,
        "account_active": True,
        "created_at": agora_iso(),
    }
    try:
        if users_collection is not None:
            await users_collection.create_index("email", unique=True)
            await users_collection.insert_one(documento)
        else:
            lista = _ler_users_arquivo()
            lista.append(documento)
            _gravar_users_arquivo(lista)
    except Exception as exc:  # noqa: BLE001
        if "duplicate" in str(exc).lower():
            return JSONResponse({"erro": "Já existe uma conta com este email."}, status_code=400)
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)

    return {"usuario": {"_id": user_id, "name": nome, "email": email}}


@app.post("/entrar")
async def entrar(payload: EntrarRequest):
    email = payload.email.strip().lower()
    senha = payload.senha
    if not email or not senha:
        return JSONResponse({"erro": "Informe email e senha."}, status_code=400)
    if len(email) > 254:
        return JSONResponse({"erro": "Email ou senha inválidos."}, status_code=401)
    # Senha errada muitas vezes na mesma conta (de qualquer IP): espera a janela virar.
    espera = await limitador.conta_travada(email)
    if espera:
        return resposta_429(espera)

    try:
        if users_collection is not None:
            documento = await users_collection.find_one({"email": email})
        else:
            documento = next((u for u in _ler_users_arquivo() if u.get("email") == email), None)
    except Exception as exc:  # noqa: BLE001
        if _banco_indisponivel(exc):
            return JSONResponse({"erro": MENSAGEM_BANCO_INDISPONIVEL}, status_code=503)
        raise

    if not documento:
        # Mesmo custo de uma senha errada: o tempo de resposta não revela se o email tem conta.
        _senha_confere(senha, {"password_hash": _hash_falso()})
        await limitador.registrar_falha_de_senha(email)
        return JSONResponse({"erro": "Email ou senha inválidos."}, status_code=401)

    if documento.get("google_sub") and not documento.get("password_hash"):
        return JSONResponse(
            {"erro": "Esta conta entra com o Google. Use o botão do Google abaixo."}, status_code=401
        )
    if not _senha_confere(senha, documento):
        await limitador.registrar_falha_de_senha(email)
        return JSONResponse({"erro": "Email ou senha inválidos."}, status_code=401)

    return {"usuario": usuario_publico(documento)}


# O bcrypt só usa os primeiros 72 bytes e, na versão 5, recusa senha maior com erro.
LIMITE_BCRYPT = 72
_HASH_FALSO: list[str] = []


def _hash_falso() -> str:
    """Hash bcrypt de uma senha qualquer, criado uma vez, para conferir quando o email não existe."""
    if not _HASH_FALSO:
        _HASH_FALSO.append(bcrypt.hashpw(uuid.uuid4().bytes, bcrypt.gensalt()).decode("utf-8"))
    return _HASH_FALSO[0]


def _senha_confere(senha: str, documento: dict) -> bool:
    hash_salvo = (documento.get("password_hash") or "").encode("utf-8")
    if not senha or not hash_salvo:
        return False
    try:
        return bcrypt.checkpw(senha.encode("utf-8"), hash_salvo)
    except ValueError:
        # Senha acima de 72 bytes ou hash corrompido: não confere (antes virava erro 500).
        return False


# --- Login com Google -------------------------------------------------------------------------
# O token é conferido aqui (login_google.py), nunca só no navegador. Uma conta que já tem senha
# só é ligada ao Google depois de a pessoa confirmar a senha: sem isso, quem cadastrou de
# propósito o email de outra pessoa ganharia acesso aos casos dela quando ela entrasse com o Google.

MENSAGEM_GOOGLE_FALHOU = "Não foi possível confirmar o login com o Google. Tente de novo."
MENSAGEM_GOOGLE_DESLIGADO = "O login com Google ainda não está disponível."
MENSAGEM_GOOGLE_OUTRA_CONTA = "Este email já está ligado a outra conta Google."


async def _usuario_por(campo: str, valor: str) -> dict | None:
    if users_collection is not None:
        return await users_collection.find_one({campo: valor})
    return next((u for u in _ler_users_arquivo() if u.get(campo) == valor), None)


async def _google_conferido(payload: EntrarGoogleRequest) -> dict | JSONResponse:
    try:
        return await verificar_credencial(payload.credencial, payload.nonce)
    except LoginGoogleIndisponivel:
        return JSONResponse({"erro": MENSAGEM_GOOGLE_DESLIGADO}, status_code=503)
    except TokenGoogleInvalido:
        return JSONResponse({"erro": MENSAGEM_GOOGLE_FALHOU, "codigo": "token_invalido"}, status_code=401)


async def _garantir_indices_google() -> None:
    if users_collection is not None:
        await users_collection.create_index("email", unique=True)
        # sparse: contas sem Google não entram no índice.
        await users_collection.create_index("google_sub", unique=True, sparse=True)


@app.post("/entrar/google")
async def entrar_com_google(payload: EntrarGoogleRequest):
    """Entra com o Google; sem conta para o email, cria uma (os termos são aceitos depois, no front)."""
    google = await _google_conferido(payload)
    if isinstance(google, JSONResponse):
        return google

    try:
        documento = await _usuario_por("google_sub", google["sub"])
        existente = None if documento else await _usuario_por("email", google["email"])
    except Exception as exc:  # noqa: BLE001
        if _banco_indisponivel(exc):
            return JSONResponse({"erro": MENSAGEM_BANCO_INDISPONIVEL}, status_code=503)
        raise
    if documento:
        return {"usuario": usuario_publico(documento)}

    if existente:
        if existente.get("google_sub"):
            return JSONResponse({"erro": MENSAGEM_GOOGLE_OUTRA_CONTA}, status_code=409)
        if existente.get("password_hash"):
            return JSONResponse(
                {
                    "erro": "Já existe uma conta Sophia com este email. Digite a senha dela uma vez para ligar o Google.",
                    "codigo": "vincular_conta",
                    "email": google["email"],
                },
                status_code=409,
            )

    agora = agora_iso()
    if existente:
        # Conta sem senha e sem Google não consegue entrar de jeito nenhum; o Google prova o email.
        documento = existente
        campos = {"google_sub": google["sub"], "google_linked_at": agora, "updated_at": agora}
    else:
        documento = {
            "_id": str(uuid.uuid4()),
            "name": google["nome"] or google["email"].split("@")[0],
            "email": google["email"],
            "google_sub": google["sub"],
            "google_linked_at": agora,
            "account_active": True,
            "created_at": agora,
        }
    try:
        await _garantir_indices_google()
        if existente:
            await _atualizar_usuario(documento["_id"], campos)
            documento.update(campos)
        elif users_collection is not None:
            await users_collection.insert_one(documento)
        else:
            lista = _ler_users_arquivo()
            lista.append(documento)
            _gravar_users_arquivo(lista)
    except Exception as exc:  # noqa: BLE001
        if "duplicate" in str(exc).lower():
            # Dois cliques quase juntos: a outra requisição já criou a conta.
            criado = await _usuario_por("google_sub", google["sub"])
            if criado:
                return {"usuario": usuario_publico(criado)}
            return JSONResponse({"erro": "Já existe uma conta com este email."}, status_code=409)
        if _banco_indisponivel(exc):
            return JSONResponse({"erro": MENSAGEM_BANCO_INDISPONIVEL}, status_code=503)
        return JSONResponse({"erro": "Não foi possível entrar com o Google agora."}, status_code=500)

    return {"usuario": usuario_publico(documento), "conta_nova": not existente}


@app.post("/entrar/google/vincular")
async def vincular_google(payload: VincularGoogleRequest):
    """Liga o Google a uma conta com senha. Exige as duas provas: o token do Google e a senha."""
    google = await _google_conferido(payload)
    if isinstance(google, JSONResponse):
        return google

    try:
        existente = await _usuario_por("email", google["email"])
        outra = await _usuario_por("google_sub", google["sub"])
    except Exception as exc:  # noqa: BLE001
        if _banco_indisponivel(exc):
            return JSONResponse({"erro": MENSAGEM_BANCO_INDISPONIVEL}, status_code=503)
        raise
    if not existente or not existente.get("password_hash"):
        return JSONResponse({"erro": "Não há conta com senha para este email."}, status_code=400)
    ligado = existente.get("google_sub")
    if ligado and ligado != google["sub"]:
        return JSONResponse({"erro": MENSAGEM_GOOGLE_OUTRA_CONTA}, status_code=409)
    if outra and outra["_id"] != existente["_id"]:
        return JSONResponse(
            {"erro": "Esta conta Google já está ligada a outra conta Sophia."}, status_code=409
        )
    # A mesma trava do login por senha: aqui também se confere a senha da conta.
    espera = await limitador.conta_travada(google["email"])
    if espera:
        return resposta_429(espera)
    if not _senha_confere(payload.senha, existente):
        await limitador.registrar_falha_de_senha(google["email"])
        return JSONResponse({"erro": "Senha incorreta."}, status_code=401)

    if not ligado:
        agora = agora_iso()
        campos = {"google_sub": google["sub"], "google_linked_at": agora, "updated_at": agora}
        try:
            await _garantir_indices_google()
            await _atualizar_usuario(existente["_id"], campos)
        except Exception as exc:  # noqa: BLE001
            if "duplicate" in str(exc).lower():
                return JSONResponse(
                    {"erro": "Esta conta Google já está ligada a outra conta Sophia."}, status_code=409
                )
            if _banco_indisponivel(exc):
                return JSONResponse({"erro": MENSAGEM_BANCO_INDISPONIVEL}, status_code=503)
            return JSONResponse({"erro": "Não foi possível ligar o Google agora."}, status_code=500)
        existente.update(campos)
    return {"usuario": usuario_publico(existente)}


async def _atualizar_usuario(user_id: str, campos: dict) -> None:
    if users_collection is not None:
        await users_collection.update_one({"_id": user_id}, {"$set": campos})
        return
    usuarios = _ler_users_arquivo()
    for item in usuarios:
        if item.get("_id") == user_id:
            item.update(campos)
    _gravar_users_arquivo(usuarios)


async def _buscar_usuario(user_id: str) -> dict | None:
    if users_collection is not None:
        return await users_collection.find_one({"_id": user_id})
    return next((u for u in _ler_users_arquivo() if u.get("_id") == user_id), None)


@app.get("/usuario/{user_id}")
async def obter_usuario(user_id: str):
    """Dados públicos do usuário da sessão (o Next só chama com o id do cookie assinado)."""
    documento = await _buscar_usuario(user_id.strip())
    if not documento:
        return JSONResponse({"erro": "Usuário não encontrado."}, status_code=404)
    return {"usuario": usuario_publico(documento)}


@app.post("/assinatura")
async def assinar(payload: AssinaturaRequest):
    """Registra a assinatura do usuário e libera a conta (account_status = ativa)."""
    user_id = payload.user_id.strip()
    plano = payload.plan_id.strip()
    if plano not in PRECO_PLANOS:
        return JSONResponse({"erro": "Plano inválido."}, status_code=400)
    if not await _buscar_usuario(user_id):
        return JSONResponse({"erro": "Usuário não encontrado."}, status_code=404)

    agora = agora_iso()
    assinatura_id = str(uuid.uuid4())
    # Só o que pode aparecer no Mongo: bandeira, final, validade e nome.
    # Número completo, CVV e CPF não entram no documento.
    cartao = {
        "brand": payload.card.brand.strip() or "desconhecida",
        "last4": payload.card.last4[-4:],
        "expiry": payload.card.expiry.strip(),
        "holder_name": payload.card.holder_name.strip(),
    }
    documento = {
        "_id": assinatura_id,
        "user_id": user_id,
        "plan_id": plano,
        "plan_name": NOME_PLANOS[plano],
        "status": "ativa",
        "platform_amount": PRECO_PLATAFORMA,
        "plan_amount": PRECO_PLANOS[plano],
        "monthly_amount": PRECO_PLATAFORMA + PRECO_PLANOS[plano],
        "card": cartao,
        "created_at": agora,
    }
    assinatura_do_usuario = {
        "id": assinatura_id,
        "plan_id": plano,
        "plan_name": NOME_PLANOS[plano],
        "monthly_amount": documento["monthly_amount"],
        "card": {
            "brand": cartao["brand"],
            "last4": cartao["last4"],
            "expiry": cartao["expiry"],
        },
        "since": agora,
    }
    try:
        if users_collection is not None:
            await users_collection.update_one(
                {"_id": user_id},
                {
                    "$set": {
                        "account_status": "ativa",
                        "subscription": assinatura_do_usuario,
                        "updated_at": agora,
                    }
                },
            )
        else:
            usuarios = _ler_users_arquivo()
            for usuario in usuarios:
                if usuario.get("_id") == user_id:
                    usuario["account_status"] = "ativa"
                    usuario["subscription"] = assinatura_do_usuario
                    usuario["updated_at"] = agora
            _gravar_users_arquivo(usuarios)
    except Exception as exc:  # noqa: BLE001
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)

    return {"assinatura": documento}


@app.post("/assinatura/plano")
async def trocar_plano(payload: TrocaPlanoRequest):
    """Troca o plano da assinatura ativa do usuário, mantendo o cartão vinculado."""
    user_id = payload.user_id.strip()
    plano = payload.plan_id.strip()
    if plano not in PRECO_PLANOS:
        return JSONResponse({"erro": "Plano inválido."}, status_code=400)

    usuario = await _buscar_usuario(user_id)
    resumo = (usuario or {}).get("subscription")
    if not usuario or usuario.get("account_status") != "ativa" or not resumo:
        return JSONResponse({"erro": "Nenhuma assinatura ativa para alterar."}, status_code=409)
    if resumo.get("plan_id") == plano:
        return JSONResponse({"erro": "Esse já é o seu plano atual."}, status_code=400)

    agora = agora_iso()
    novo_resumo = {
        **resumo,
        "plan_id": plano,
        "plan_name": NOME_PLANOS[plano],
        "monthly_amount": PRECO_PLATAFORMA + PRECO_PLANOS[plano],
    }
    try:
        if users_collection is not None:
            await users_collection.update_one(
                {"_id": user_id}, {"$set": {"subscription": novo_resumo, "updated_at": agora}}
            )
        else:
            usuarios = _ler_users_arquivo()
            for item in usuarios:
                if item.get("_id") == user_id:
                    item["subscription"] = novo_resumo
                    item["updated_at"] = agora
            _gravar_users_arquivo(usuarios)
    except Exception as exc:  # noqa: BLE001
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)

    return {"usuario": usuario_publico({**usuario, "subscription": novo_resumo})}


@app.post("/conta/cancelar")
async def cancelar_conta(payload: CancelarContaRequest):
    """Marca account_active = false. O acesso segue até o fim do mês já pago."""
    user_id = payload.user_id.strip()
    if not user_id:
        return JSONResponse({"erro": "Usuário não encontrado."}, status_code=400)

    usuario = await _buscar_usuario(user_id)
    if not usuario:
        return JSONResponse({"erro": "Usuário não encontrado."}, status_code=404)
    if usuario.get("account_active") is False:
        return {"usuario": usuario_publico(usuario)}

    agora = agora_iso()
    try:
        if users_collection is not None:
            await users_collection.update_one(
                {"_id": user_id},
                {"$set": {"account_active": False, "updated_at": agora}},
            )
        else:
            usuarios = _ler_users_arquivo()
            for item in usuarios:
                if item.get("_id") == user_id:
                    item["account_active"] = False
                    item["updated_at"] = agora
            _gravar_users_arquivo(usuarios)
    except Exception as exc:  # noqa: BLE001
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)

    usuario["account_active"] = False
    return {"usuario": usuario_publico(usuario)}


@app.post("/conta/aceitar-termos")
async def aceitar_termos(payload: AceiteTermosRequest):
    """Grava na conta o aceite dos termos de uso (data e versão). Aceitar de novo não muda a data."""
    user_id = payload.user_id.strip()
    if not user_id:
        return JSONResponse({"erro": "Usuário não encontrado."}, status_code=400)

    usuario = await _buscar_usuario(user_id)
    if not usuario:
        return JSONResponse({"erro": "Usuário não encontrado."}, status_code=404)
    if usuario.get("terms_version") == VERSAO_TERMOS and usuario.get("terms_accepted_at"):
        return {"usuario": usuario_publico(usuario)}

    agora = agora_iso()
    campos = {"terms_accepted_at": agora, "terms_version": VERSAO_TERMOS, "updated_at": agora}
    try:
        if users_collection is not None:
            await users_collection.update_one({"_id": user_id}, {"$set": campos})
        else:
            usuarios = _ler_users_arquivo()
            for item in usuarios:
                if item.get("_id") == user_id:
                    item.update(campos)
            _gravar_users_arquivo(usuarios)
    except Exception as exc:  # noqa: BLE001
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)

    usuario.update(campos)
    return {"usuario": usuario_publico(usuario)}


@app.get("/caso")
async def obter_caso(user_id: str = "", caso_id: str = ""):
    user_id = user_id.strip()
    caso_id = caso_id.strip()
    if not user_id or not caso_id:
        return JSONResponse({"erro": "Informe user_id e caso_id."}, status_code=400)
    if case_collection is None:
        return JSONResponse({"erro": "MongoDB não configurado."}, status_code=503)

    consulta_id = ObjectId(caso_id) if ObjectId.is_valid(caso_id) else caso_id
    # Aceita o _id do Mongo ou o caso_id da aplicação.
    documento = await case_collection.find_one(
        {"user_id": user_id, "$or": [{"_id": consulta_id}, {"caso_id": caso_id}]}
    )
    if not documento:
        return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)

    documento["_id"] = str(documento["_id"])
    documento["transcript"] = _entradas_transcript(documento)
    return documento


async def _documentos_do_usuario(user_id: str) -> list[dict]:
    if case_collection is None:
        return [item for item in _ler_cases_arquivo() if item.get("user_id") == user_id]
    return await case_collection.find({"user_id": user_id}).to_list(length=1000)


async def _buscar_caso_do_usuario(user_id: str, caso_id: str) -> dict | None:
    if case_collection is None:
        return next(
            (item for item in _ler_cases_arquivo() if item.get("user_id") == user_id and _mesmo_caso(item, caso_id)),
            None,
        )
    consulta_id = ObjectId(caso_id) if ObjectId.is_valid(caso_id) else caso_id
    return await case_collection.find_one(
        {"user_id": user_id, "$or": [{"_id": consulta_id}, {"caso_id": caso_id}]}
    )


def _filtro_caso(user_id: str, caso_id: str) -> dict:
    consulta_id = ObjectId(caso_id) if ObjectId.is_valid(caso_id) else caso_id
    return {"user_id": user_id, "$or": [{"caso_id": caso_id}, {"_id": consulta_id}]}


@app.get("/casos")
async def listar_casos(user_id: str = ""):
    user_id = user_id.strip()
    if not user_id:
        return JSONResponse({"erro": "Informe o usuário."}, status_code=400)
    documentos = await _documentos_do_usuario(user_id)
    casos = [_caso_publico(item) for item in documentos if item.get("in_system") is not False]
    casos.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    return {"casos": casos}


def _so_texto(payload: dict, campos: tuple) -> bool:
    """Os campos do corpo são texto (ou ausentes). Um objeto como {"$ne": null} vira 400 antes de
    chegar a uma consulta do MongoDB."""
    return all(payload.get(c) is None or isinstance(payload.get(c), str) for c in campos)


@app.post("/casos")
async def criar_caso(payload: dict):
    if not _so_texto(payload, ("user_id", "caso_id", "title", "client_name", "legal_area")):
        return JSONResponse({"erro": "Dados inválidos."}, status_code=400)
    user_id = (payload.get("user_id") or "").strip()
    caso_id = (payload.get("caso_id") or "").strip()
    title = (payload.get("title") or "").strip()
    client_name = (payload.get("client_name") or "").strip()
    legal_area = (payload.get("legal_area") or "").strip()
    if not user_id:
        return JSONResponse({"erro": "Informe o usuário."}, status_code=400)
    if not _caso_id_valido(caso_id):
        return JSONResponse({"erro": "Identificador do caso inválido."}, status_code=400)
    if not title or not client_name:
        return JSONResponse({"erro": "Informe o título e o cliente."}, status_code=400)
    if legal_area not in AREAS_JURIDICAS:
        return JSONResponse({"erro": "Escolha a área jurídica."}, status_code=400)
    if len(title) > 200 or len(client_name) > 200:
        return JSONResponse({"erro": "Título, cliente ou área longo demais."}, status_code=400)

    agora = agora_iso()
    campos = {
        "user_id": user_id,
        "caso_id": caso_id,
        "title": title,
        "client_name": client_name,
        "legal_area": legal_area,
        "in_system": True,
        "updated_at": agora,
    }
    if case_collection is None:
        lista = _ler_cases_arquivo()
        existente = next((item for item in lista if item.get("user_id") == user_id and _mesmo_caso(item, caso_id)), None)
        if existente:
            existente.update(campos)
        else:
            lista.append({
                **campos,
                "_id": caso_id,
                "status": "gravacao_pendente",
                "folder": "ativo",
                "documents": [],
                "transcript": [],
                "created_at": agora,
            })
        _gravar_cases_arquivo(lista)
        salvo = next(item for item in lista if item.get("user_id") == user_id and _mesmo_caso(item, caso_id))
        return {"caso": _caso_publico(salvo)}

    await case_collection.update_one(
        {"user_id": user_id, "caso_id": caso_id},
        {
            "$set": campos,
            "$setOnInsert": {
                "status": "gravacao_pendente",
                "folder": "ativo",
                "documents": [],
                "transcript": [],
                "created_at": agora,
            },
        },
        upsert=True,
    )
    salvo = await _buscar_caso_do_usuario(user_id, caso_id)
    return {"caso": _caso_publico(salvo or campos)}


@app.patch("/casos/{caso_id}")
async def atualizar_caso(caso_id: str, payload: dict):
    if not _so_texto(payload, ("user_id", "folder", "status", "legal_area")):
        return JSONResponse({"erro": "Dados inválidos."}, status_code=400)
    user_id = (payload.get("user_id") or "").strip()
    if not user_id:
        return JSONResponse({"erro": "Informe o usuário."}, status_code=400)
    campos: dict = {"updated_at": agora_iso()}
    if payload.get("folder") is not None:
        pasta = payload.get("folder")
        if pasta not in PASTAS_CASO:
            return JSONResponse({"erro": "Pasta inválida."}, status_code=400)
        campos["folder"] = pasta
    if payload.get("status") is not None:
        status = payload.get("status")
        if status not in STATUS_CASO:
            return JSONResponse({"erro": "Status inválido."}, status_code=400)
        campos["status"] = status
    if payload.get("legal_area") is not None:
        # Corrigir a área muda a orientação da IA a partir da próxima análise, chat ou minuta.
        area = str(payload.get("legal_area") or "").strip()
        if area not in AREAS_JURIDICAS:
            return JSONResponse({"erro": "Escolha a área jurídica."}, status_code=400)
        campos["legal_area"] = area
    if len(campos) == 1:
        return JSONResponse({"erro": "Nada para atualizar."}, status_code=400)

    if case_collection is None:
        lista = _ler_cases_arquivo()
        salvo = next((item for item in lista if item.get("user_id") == user_id and _mesmo_caso(item, caso_id)), None)
        if not salvo:
            return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)
        salvo.update(campos)
        _gravar_cases_arquivo(lista)
        return {"caso": _caso_publico(salvo)}

    resultado = await case_collection.update_one(_filtro_caso(user_id, caso_id), {"$set": campos})
    if resultado.matched_count == 0:
        return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)
    salvo = await _buscar_caso_do_usuario(user_id, caso_id)
    return {"caso": _caso_publico(salvo or {"caso_id": caso_id, **campos})}


@app.delete("/casos/{caso_id}")
async def excluir_caso(caso_id: str, user_id: str = ""):
    """Tira o caso da tela do cliente sem apagar o documento.

    ``in_system`` fica false. true significa que o caso ainda aparece para o usuário.
    """
    user_id = user_id.strip()
    if not user_id:
        return JSONResponse({"erro": "Informe o usuário."}, status_code=400)
    campos = {"in_system": False, "updated_at": agora_iso()}
    if case_collection is None:
        lista = _ler_cases_arquivo()
        salvo = next((item for item in lista if item.get("user_id") == user_id and _mesmo_caso(item, caso_id)), None)
        if not salvo:
            return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)
        salvo.update(campos)
        _gravar_cases_arquivo(lista)
        return Response(status_code=204)

    resultado = await case_collection.update_one(_filtro_caso(user_id, caso_id), {"$set": campos})
    if resultado.matched_count == 0:
        return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)
    return Response(status_code=204)


def _duracao_audio(valor) -> int | None:
    """Segundos do áudio enviado ou gravado. Ausente ou inválido não impede o salvamento."""
    if valor is None or isinstance(valor, bool):
        return None
    try:
        segundos = int(round(float(valor)))
    except (TypeError, ValueError):
        return None
    if segundos <= 0 or segundos > 360_000:
        return None
    return segundos


def _transcript(texto: str, momento: str, duracao_segundos: int | None, origem: str = "audio") -> dict:
    """Um item de `case.transcript`. `source`: "audio" (transcrição) ou "manual" (escrito à mão)."""
    entrada = {"id": str(uuid.uuid4()), "text": texto, "source": origem, "created_at": momento}
    if duracao_segundos is not None:
        entrada["duration_seconds"] = duracao_segundos
    return entrada


async def _anexar_transcript(filtro: dict, entrada: dict, momento: str) -> bool:
    """Acrescenta um item em `transcript` (o array só cresce). Devolve False se o caso não existe.

    Casos antigos têm `transcript` como objeto único (ou nulo): vira array antes do push.
    """
    atual = await case_collection.find_one(filtro, {"transcript": 1})
    if atual is None:
        return False
    bruto = atual.get("transcript")
    if not isinstance(bruto, list):
        legado = [bruto] if isinstance(bruto, dict) and str(bruto.get("text") or "").strip() else []
        await case_collection.update_one(
            {"$and": [filtro, {"transcript": {"$not": {"$type": "array"}}}]},
            {"$set": {"transcript": legado}},
        )
    await case_collection.update_one(
        filtro, {"$push": {"transcript": entrada}, "$set": {"updated_at": momento}}
    )
    return True


@app.post("/salvar-transcricao")
async def salvar_transcricao(payload: dict):
    """Acrescenta um relato em `transcript` do caso, na collection case.

    `transcript` é um array: cada item tem id, text, source ("audio" ou "manual", este para o
    relato escrito à mão), created_at e, no áudio, duration_seconds. Nada é gravado em outra
    collection; os documentos anexados ficam em `documents`.
    """
    # Só texto: um objeto aqui (ex.: {"$ne": null}) nunca chega a uma consulta do Mongo.
    campos = {chave: payload.get(chave) for chave in ("texto", "user_id", "caso_id", "origem")}
    if any(valor is not None and not isinstance(valor, str) for valor in campos.values()):
        return JSONResponse({"erro": "Dados inválidos."}, status_code=400)
    texto = (campos["texto"] or "").strip()
    user_id = (campos["user_id"] or "").strip()
    caso_id = (campos["caso_id"] or "").strip()
    origem = (campos["origem"] or "audio").strip().lower()
    duracao_segundos = _duracao_audio(payload.get("duracao_segundos"))
    if not texto:
        return {"erro": "Texto vazio, nada para salvar."}
    if len(texto) > LIMITE_TEXTO_RELATO:
        return JSONResponse({"erro": "O relato é grande demais para salvar."}, status_code=413)
    if caso_id and not _caso_id_valido(caso_id):
        return JSONResponse({"erro": "Caso inválido."}, status_code=400)
    if not user_id:
        return JSONResponse(
            {"erro": "Informe o usuário para vincular a transcrição."},
            status_code=400,
        )
    if origem not in ORIGENS_TRANSCRIPT:
        return JSONResponse({"erro": "Origem do relato inválida."}, status_code=400)
    if origem == "manual":
        duracao_segundos = None

    agora = time.strftime("%Y-%m-%d_%H-%M-%S")
    momento = agora_iso()
    # No Vercel o disco é só leitura; o relato vale o que entra no Mongo.
    nome_arquivo_txt = None
    if not os.getenv("VERCEL"):
        try:
            pasta_txt = PASTA_BACK / "transcricoes"
            os.makedirs(pasta_txt, exist_ok=True)
            caminho = pasta_txt / f"transcricao_{agora}.txt"
            caminho.write_text(texto, encoding="utf-8")
            nome_arquivo_txt = str(caminho)
        except OSError:
            pass

    resultado = {}
    if nome_arquivo_txt:
        resultado["arquivo_txt"] = nome_arquivo_txt
    entrada = _transcript(texto, momento, duracao_segundos, origem)

    if case_collection is not None:
        try:
            if caso_id:
                # Único por (usuário, caso) só onde há caso_id: documentos antigos da
                # coleção não têm o campo e, como duplicados de caso_id nulo, faziam a
                # criação do índice — e com ela todo salvamento — falhar.
                await case_collection.create_index(
                    [("user_id", 1), ("caso_id", 1)],
                    unique=True,
                    partialFilterExpression={"caso_id": {"$type": "string"}},
                )
                filtro = {"user_id": user_id, "caso_id": caso_id}
                await case_collection.update_one(
                    filtro,
                    {
                        "$set": {"user_id": user_id, "caso_id": caso_id},
                        "$setOnInsert": {"created_at": momento, "documents": [], "transcript": []},
                    },
                    upsert=True,
                )
                await _anexar_transcript(filtro, entrada, momento)
                await case_collection.update_one(
                    {
                        "user_id": user_id,
                        "caso_id": caso_id,
                        "$or": [
                            {"status": {"$exists": False}},
                            {"status": None},
                            {"status": "gravacao_pendente"},
                        ],
                    },
                    {"$set": {"status": "em_analise"}},
                )
                salvo = await case_collection.find_one(filtro)
                resultado["case_id"] = str(salvo["_id"]) if salvo else caso_id
            else:
                caso = {
                    "user_id": user_id,
                    "transcript": [entrada],
                    "documents": [],
                    "created_at": momento,
                    "updated_at": momento,
                }
                insercao = await case_collection.insert_one(caso)
                resultado["case_id"] = str(insercao.inserted_id)
        except Exception as exc:  # noqa: BLE001
            log.error("salvar-transcricao: falha no MongoDB", exc_info=exc)
            resultado["erro_mongo"] = "Não foi possível gravar o relato no banco."
    else:
        resultado["aviso"] = "MONGODB_URI não configurada — salvo só localmente em .txt."

    return resultado


TIPOS_DOCUMENTO = {"pdf", "docx", "txt"}
MAX_DOCUMENTOS_CASO = 10
TAMANHO_MAX_DOCUMENTO = 15 * 1024 * 1024
# Assinatura dos arquivos: confere o conteúdo real, não só a extensão.
ASSINATURAS_DOCUMENTO = {"pdf": b"%PDF", "docx": b"PK"}


class _LimiteDocumentos(Exception):
    pass


def _anexar_documento_arquivo(user_id: str, caso_id: str, documento: dict, momento: str) -> bool:
    lista = _ler_cases_arquivo()
    caso = next((item for item in lista if item.get("user_id") == user_id and _mesmo_caso(item, caso_id)), None)
    if not caso:
        return False
    if len(caso.get("documents") or []) >= MAX_DOCUMENTOS_CASO:
        raise _LimiteDocumentos()
    caso.setdefault("documents", []).append(documento)
    caso["updated_at"] = momento
    if caso.get("status") in (None, "gravacao_pendente"):
        caso["status"] = "em_analise"
    _gravar_cases_arquivo(lista)
    return True


@app.post("/salvar-documento")
async def salvar_documento(payload: dict):
    """Anexa um texto já extraído (PDF, DOCX ou TXT) em documents do caso.

    Não grava em transcript: no repositório o arquivo fica na aba Documentos.
    """
    if any(payload.get(c) is not None and not isinstance(payload.get(c), str)
           for c in ("nome", "tipo", "texto", "user_id", "caso_id")):
        return JSONResponse({"erro": "Dados inválidos."}, status_code=400)
    nome = (payload.get("nome") or "").strip()
    tipo = (payload.get("tipo") or "").strip().lower().lstrip(".")
    texto = (payload.get("texto") or "").strip()
    user_id = (payload.get("user_id") or "").strip()
    caso_id = (payload.get("caso_id") or "").strip()
    if not user_id or not _caso_id_valido(caso_id):
        return JSONResponse({"erro": "Informe o caso para anexar o documento."}, status_code=400)
    if tipo not in TIPOS_DOCUMENTO:
        return JSONResponse({"erro": "Envie um PDF, DOCX ou TXT."}, status_code=400)
    if len(texto) < 20:
        return JSONResponse({"erro": "Não foi possível ler texto suficiente neste arquivo."}, status_code=400)
    if len(texto) > 500_000 or len(nome) > 180:
        return JSONResponse({"erro": "O arquivo é grande demais para anexar."}, status_code=400)

    momento = agora_iso()
    documento = {
        "id": str(uuid.uuid4()),
        "name": nome or f"documento.{tipo}",
        "type": tipo,
        "text": texto,
        "created_at": momento,
    }
    try:
        if case_collection is not None:
            filtro = _filtro_caso(user_id, caso_id)
            # O limite entra no próprio filtro: o push só acontece se ainda há vaga (sem corrida).
            resultado = await case_collection.update_one(
                {"$and": [filtro, {f"documents.{MAX_DOCUMENTOS_CASO - 1}": {"$exists": False}}]},
                {"$push": {"documents": documento}, "$set": {"updated_at": momento}},
            )
            if resultado.matched_count == 0:
                if await case_collection.find_one(filtro, {"_id": 1}):
                    return JSONResponse(
                        {"erro": f"Limite de {MAX_DOCUMENTOS_CASO} documentos por caso atingido."},
                        status_code=409,
                    )
                return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)
            await case_collection.update_one(
                {
                    "$and": [
                        _filtro_caso(user_id, caso_id),
                        {
                            "$or": [
                                {"status": {"$exists": False}},
                                {"status": None},
                                {"status": "gravacao_pendente"},
                            ]
                        },
                    ]
                },
                {"$set": {"status": "em_analise"}},
            )
        elif not _anexar_documento_arquivo(user_id, caso_id, documento, momento):
            return JSONResponse({"erro": "Caso não encontrado."}, status_code=404)
    except _LimiteDocumentos:
        return JSONResponse(
            {"erro": f"Limite de {MAX_DOCUMENTOS_CASO} documentos por caso atingido."}, status_code=409
        )
    except Exception as exc:  # noqa: BLE001
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)
    return {"documento": {"id": documento["id"], "name": documento["name"], "type": documento["type"]}}


@app.post("/anexar-documento")
async def anexar_documento(
    user_id: str = Form(""),
    caso_id: str = Form(""),
    arquivo: UploadFile = File(...),
):
    """Recebe PDF, DOCX ou TXT, extrai só o texto aqui no servidor e anexa em documents do caso."""
    nome = (arquivo.filename or "").strip()
    tipo = nome.rsplit(".", 1)[-1].lower() if "." in nome else ""
    if tipo not in TIPOS_DOCUMENTO:
        return JSONResponse({"erro": "Envie um PDF, DOCX ou TXT."}, status_code=415)

    conteudo = await arquivo.read(TAMANHO_MAX_DOCUMENTO + 1)
    if len(conteudo) > TAMANHO_MAX_DOCUMENTO:
        return JSONResponse({"erro": "O arquivo passa de 15 MB."}, status_code=413)
    assinatura = ASSINATURAS_DOCUMENTO.get(tipo)
    if assinatura and not conteudo.startswith(assinatura):
        return JSONResponse({"erro": f"O arquivo não parece ser um {tipo.upper()} válido."}, status_code=400)

    try:
        extraido = await asyncio.to_thread(extract_text, nome, conteudo)
    except Exception as exc:  # noqa: BLE001
        log.warning("anexar-documento: falha ao extrair texto de %r: %s", nome, exc)
        return JSONResponse({"erro": "Não foi possível ler o arquivo. Confira se ele abre normalmente."},
                            status_code=422)
    if len(extraido.text) < 20:
        return JSONResponse(
            {"erro": "Não encontrei texto neste arquivo. Se for um PDF escaneado (imagem), ele precisa de OCR antes."},
            status_code=422,
        )

    resposta = await salvar_documento(
        {"user_id": user_id, "caso_id": caso_id, "nome": nome, "tipo": tipo, "texto": extraido.text}
    )
    if isinstance(resposta, JSONResponse):
        return resposta
    return {**resposta, "texto": extraido.text}


@app.delete("/casos/{caso_id}/documentos/{documento_id}")
async def excluir_documento(caso_id: str, documento_id: str, user_id: str = ""):
    """Tira do caso um documento anexado por engano: sai do repositório e do contexto da IA.

    As análises já geradas continuam no histórico; a próxima não considera mais o arquivo.
    """
    user_id, documento_id = user_id.strip(), documento_id.strip()
    if not user_id or not documento_id:
        return JSONResponse({"erro": "Informe o usuário e o documento."}, status_code=400)
    momento = agora_iso()
    try:
        if case_collection is not None:
            resultado = await case_collection.update_one(
                {"$and": [_filtro_caso(user_id, caso_id), {"documents.id": documento_id}]},
                {"$pull": {"documents": {"id": documento_id}}, "$set": {"updated_at": momento}},
            )
            if resultado.matched_count == 0:
                return JSONResponse({"erro": "Documento não encontrado."}, status_code=404)
        else:
            lista = _ler_cases_arquivo()
            caso = next(
                (item for item in lista if item.get("user_id") == user_id and _mesmo_caso(item, caso_id)), None
            )
            documentos = (caso or {}).get("documents") or []
            restantes = [item for item in documentos if item.get("id") != documento_id]
            if not caso or len(restantes) == len(documentos):
                return JSONResponse({"erro": "Documento não encontrado."}, status_code=404)
            caso["documents"] = restantes
            caso["updated_at"] = momento
            _gravar_cases_arquivo(lista)
    except Exception as exc:  # noqa: BLE001
        return erro_interno("Não foi possível concluir agora. Tente de novo.", exc)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Análise preliminar, chat e minutas (módulo `analise`)
# ---------------------------------------------------------------------------


async def contexto_do_caso(user_id: str, caso_id: str) -> dict | None:
    """Dados do caso para a IA. None = caso inexistente, de outro usuário ou excluído."""
    documento = await _buscar_caso_do_usuario(user_id, caso_id)
    if not documento or documento.get("in_system") is False:
        return None
    # Os relatos vêm só do próprio caso: cada item de `transcript`, em ordem cronológica.
    relatos = [
        {"texto": item["text"], "criado_em": item.get("created_at"), "origem": item.get("source")}
        for item in _entradas_transcript(documento)
    ]
    return {
        "titulo": documento.get("title") or "",
        "cliente": documento.get("client_name") or "",
        "area": documento.get("legal_area") or None,
        "relatos": relatos,
        "documentos": [d for d in documento.get("documents") or [] if isinstance(d, dict)],
    }


async def marcar_caso_analisado(user_id: str, caso_id: str, versao: int) -> None:
    if case_collection is None:
        return
    filtro = _filtro_caso(user_id, caso_id)
    await case_collection.update_one(filtro, {"$set": {"analysis_version": versao, "updated_at": agora_iso()}})
    await case_collection.update_one(
        {"$and": [filtro, {"status": {"$in": [None, "gravacao_pendente"]}}]},
        {"$set": {"status": "em_analise"}},
    )


app.include_router(criar_router_analise(contexto_do_caso, lambda: armazenamento_ia, marcar_caso_analisado))


# ---------------------------------------------------------------------------
# Acompanhamento de prazos (módulo `prazos`)
# ---------------------------------------------------------------------------


async def caso_do_usuario(user_id: str, caso_id: str) -> bool:
    """O caso existe, é do usuário e não foi excluído. Vale para ligar um processo a ele."""
    if not _caso_id_valido(caso_id):
        return False
    documento = await _buscar_caso_do_usuario(user_id, caso_id)
    return bool(documento) and documento.get("in_system") is not False


app.include_router(criar_router_prazos(lambda: armazenamento_prazos, caso_do_usuario))


@app.websocket("/ws/transcribe")
async def websocket_transcribe(websocket: WebSocket):
    await websocket.accept()

    try:
        while True:
            audio_bytes = await websocket.receive_bytes()
            if not audio_bytes:
                continue
            try:
                if servico_de_transcricao() == "local":
                    texto = await asyncio.to_thread(transcrever_bloco, audio_bytes)
                else:
                    texto = await transcrever_audio(audio_bytes, "bloco.webm")
            except Exception as exc:  # noqa: BLE001
                await websocket.send_json(
                    {"type": "error", "message": "Falha ao transcrever este trecho."}
                )
                continue
            if texto:
                await websocket.send_json(
                    {"type": "transcript", "text": texto, "is_final": True}
                )
    except WebSocketDisconnect:
        pass
