"""Proteções da API: chave entre o servidor do Next e o backend, e limite de uso por rota.

O navegador nunca fala com este backend: toda chamada passa pelas rotas de servidor do Next, que
leem o usuário do cookie assinado. Por isso:

- Com SOPHIA_API_SECRET definida, toda rota (menos "/" e "/health") exige o cabeçalho
  X-Sophia-Chave com o mesmo valor. Quem descobrir a URL do backend e chamar direto, com o
  user_id de outra pessoa, recebe 401. O mesmo valor fica no projeto do front na Vercel.
- Rotas que gastam IA, que conferem senha ou que criam conta têm limite de uso por janela de
  tempo, por usuário ou por IP (o Next repassa os dois em X-Sophia-Usuario e X-Sophia-IP). Os
  contadores ficam no MongoDB, então valem para todas as instâncias da Vercel ao mesmo tempo.
"""

import hmac
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from fastapi.responses import JSONResponse

log = logging.getLogger("sophia.seguranca")

CABECALHO_CHAVE = "x-sophia-chave"
CABECALHO_IP = "x-sophia-ip"
CABECALHO_USUARIO = "x-sophia-usuario"
# Abertas sem chave: só dizem que a API está no ar.
ROTAS_LIVRES = {"/", "/health"}

MENSAGEM_SEM_ACESSO = "Acesso não autorizado."


def chave_da_api() -> str:
    return os.getenv("SOPHIA_API_SECRET", "").strip()


def protecao_ligada() -> bool:
    return bool(chave_da_api())


def chave_confere(recebida: str, esperada: str) -> bool:
    """Comparação em tempo constante (não revela, pelo tempo de resposta, quantos caracteres batem)."""
    return bool(esperada) and hmac.compare_digest(recebida.encode("utf-8"), esperada.encode("utf-8"))


def origens_cors() -> List[str]:
    """Origens de navegador aceitas. Vazio por padrão: o navegador não chama este backend direto."""
    return [o.strip() for o in os.getenv("SOPHIA_CORS_ORIGENS", "").split(",") if o.strip()]


# --- Limite de uso ------------------------------------------------------------------------------

# (método, caminho, nome do limite, máximo, janela em segundos, conta por "usuario" ou "ip").
# Folgados para o uso normal de um escritório; apertados para um robô que tenta senhas, cria
# contas em massa ou dispara a IA sem parar para gastar a conta da OpenAI.
REGRAS: List[Tuple[str, "re.Pattern[str]", str, int, int, str]] = [
    ("POST", re.compile(r"^/entrar$"), "entrar", 20, 15 * 60, "ip"),
    ("POST", re.compile(r"^/entrar/google(/vincular)?$"), "google", 20, 15 * 60, "ip"),
    ("POST", re.compile(r"^/cadastro$"), "cadastro", 5, 60 * 60, "ip"),
    ("POST", re.compile(r"^/analise/[^/]+$"), "analise", 15, 10 * 60, "usuario"),
    ("POST", re.compile(r"^/chat/[^/]+(/stream)?$"), "chat", 30, 5 * 60, "usuario"),
    ("POST", re.compile(r"^/pecas/[^/]+$"), "minuta", 10, 10 * 60, "usuario"),
    ("POST", re.compile(r"^/transcribe$"), "transcricao", 30, 60 * 60, "usuario"),
    ("POST", re.compile(r"^/revisar-transcricao$"), "revisao", 30, 60 * 60, "usuario"),
    ("POST", re.compile(r"^/(salvar|anexar)-documento$"), "documentos", 60, 10 * 60, "usuario"),
    ("POST", re.compile(r"^/salvar-transcricao$"), "relatos", 60, 10 * 60, "usuario"),
    ("POST", re.compile(r"^/prazos/(sincronizar|monitoramentos)$"), "djen", 20, 10 * 60, "usuario"),
]

# Senha errada seguida na mesma conta (de qualquer IP): trava a conta por um tempo.
FALHAS_DE_SENHA = (10, 15 * 60)


def regra_da_rota(metodo: str, caminho: str) -> Optional[Tuple[str, int, int, str]]:
    for metodo_regra, padrao, nome, maximo, janela, por in REGRAS:
        if metodo == metodo_regra and padrao.match(caminho):
            return nome, maximo, janela, por
    return None


def mensagem_de_espera(segundos: int) -> str:
    minutos = max(1, round(segundos / 60))
    return (f"Muitas tentativas em pouco tempo. Tente de novo em {minutos} "
            f"{'minuto' if minutos == 1 else 'minutos'}.")


def resposta_429(segundos: int) -> JSONResponse:
    return JSONResponse({"erro": mensagem_de_espera(segundos)}, status_code=429,
                        headers={"Retry-After": str(max(1, int(segundos)))})


class Limitador:
    """Contador por janela fixa. No MongoDB (coleção `limites_de_uso`, que se apaga sozinha pelo
    índice TTL) quando há banco; em memória quando não há (testes e máquina local sem Mongo).

    Se o banco falhar, deixa passar: o limite protege a conta da IA, mas não pode derrubar o
    sistema inteiro junto com o banco.
    """

    def __init__(self, mongo_db=None, relogio=time.time):
        self.colecao = mongo_db["limites_de_uso"] if mongo_db is not None else None
        self.relogio = relogio
        self.memoria: Dict[str, int] = {}
        self._indice_criado = False

    def _janela(self, chave: str, janela: int) -> Tuple[str, float]:
        agora = self.relogio()
        indice = int(agora // janela)
        fim = (indice + 1) * janela
        return f"{chave}:{indice}", fim

    async def _contagem(self, id_janela: str, fim: float, somar: int) -> int:
        if self.colecao is None:
            # Remove janelas vencidas para a memória não crescer sem limite.
            if len(self.memoria) > 10_000:
                self.memoria.clear()
            self.memoria[id_janela] = self.memoria.get(id_janela, 0) + somar
            return self.memoria[id_janela]
        if not self._indice_criado:
            await self.colecao.create_index("expira_em", expireAfterSeconds=0)
            self._indice_criado = True
        if somar == 0:
            doc = await self.colecao.find_one({"_id": id_janela})
            return int((doc or {}).get("n", 0))
        from pymongo import ReturnDocument

        doc = await self.colecao.find_one_and_update(
            {"_id": id_janela},
            {"$inc": {"n": somar},
             "$setOnInsert": {"expira_em": datetime.fromtimestamp(fim, tz=timezone.utc)}},
            upsert=True, return_document=ReturnDocument.AFTER)
        return int(doc.get("n", 0))

    async def consumir(self, chave: str, maximo: int, janela: int) -> int:
        """Conta mais um uso. Devolve 0 se ainda cabe, ou os segundos até a janela virar."""
        id_janela, fim = self._janela(chave, janela)
        try:
            usados = await self._contagem(id_janela, fim, 1)
        except Exception:  # noqa: BLE001
            log.exception("limite de uso indisponível; deixando passar")
            return 0
        return 0 if usados <= maximo else max(1, int(fim - self.relogio()))

    async def bloqueado(self, chave: str, maximo: int, janela: int) -> int:
        """Sem contar uso: 0 se ainda cabe, ou os segundos até liberar."""
        id_janela, fim = self._janela(chave, janela)
        try:
            usados = await self._contagem(id_janela, fim, 0)
        except Exception:  # noqa: BLE001
            log.exception("limite de uso indisponível; deixando passar")
            return 0
        return 0 if usados < maximo else max(1, int(fim - self.relogio()))

    async def registrar_falha_de_senha(self, email: str) -> None:
        maximo, janela = FALHAS_DE_SENHA
        await self.consumir(f"senha:{email}", maximo, janela)

    async def conta_travada(self, email: str) -> int:
        maximo, janela = FALHAS_DE_SENHA
        return await self.bloqueado(f"senha:{email}", maximo, janela)


# --- Middleware ---------------------------------------------------------------------------------

def _cabecalho(scope, nome: str) -> str:
    alvo = nome.encode("latin-1")
    for chave, valor in scope.get("headers") or []:
        if chave.lower() == alvo:
            return valor.decode("latin-1").strip()
    return ""


def identidade(scope, por: str) -> str:
    """Quem conta no limite: o usuário (cookie assinado, lido pelo Next) ou o IP do navegador."""
    if por == "usuario":
        usuario = _cabecalho(scope, CABECALHO_USUARIO)[:120]
        if usuario:
            return f"u:{usuario}"
    ip = _cabecalho(scope, CABECALHO_IP).split(",")[0].strip()[:64]
    if not ip:
        cliente = scope.get("client")
        ip = cliente[0] if cliente else "desconhecido"
    return f"ip:{ip}"


class ProtecaoDaApi:
    """Middleware ASGI (vale para HTTP e WebSocket): confere a chave e aplica o limite de uso."""

    def __init__(self, app, limitador: Callable[[], Limitador]):
        self.app = app
        # Função, não o objeto: os testes trocam o limitador do main por um só em memória.
        self.limitador = limitador

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        caminho = scope.get("path") or ""
        metodo = scope.get("method", "GET")
        chave = chave_da_api()
        if chave and caminho not in ROTAS_LIVRES and metodo != "OPTIONS":
            if not chave_confere(_cabecalho(scope, CABECALHO_CHAVE), chave):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await JSONResponse({"erro": MENSAGEM_SEM_ACESSO}, status_code=401)(scope, receive, send)
                return

        regra = regra_da_rota(metodo, caminho) if scope["type"] == "http" else None
        if regra:
            nome, maximo, janela, por = regra
            espera = await self.limitador().consumir(f"{nome}:{identidade(scope, por)}", maximo, janela)
            if espera:
                log.warning("limite '%s' atingido em %s", nome, caminho)
                await resposta_429(espera)(scope, receive, send)
                return
        await self.app(scope, receive, send)
