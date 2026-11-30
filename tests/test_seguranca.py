"""Proteções da API (seguranca.py e o que o main.py faz com elas).

Sem rede e sem MongoDB de verdade: o limite de uso roda em memória.
Rodar em backend/:  python -m unittest discover -s tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import bcrypt  # noqa: E402
from fastapi import FastAPI, WebSocket  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import seguranca  # noqa: E402
from seguranca import Limitador, ProtecaoDaApi  # noqa: E402

CHAVE = "chave-de-teste-com-tamanho-suficiente"


class _Ambiente:
    def __init__(self, **valores):
        self.valores, self.antes = valores, {}

    def __enter__(self):
        for nome, valor in self.valores.items():
            self.antes[nome] = os.environ.get(nome)
            if valor is None:
                os.environ.pop(nome, None)
            else:
                os.environ[nome] = valor

    def __exit__(self, *_):
        for nome, valor in self.antes.items():
            if valor is None:
                os.environ.pop(nome, None)
            else:
                os.environ[nome] = valor


class Relogio:
    def __init__(self, agora=1_000_000.0):
        self.agora = agora

    def __call__(self):
        return self.agora


def app_de_teste(limitador):
    app = FastAPI()

    @app.get("/")
    async def raiz():
        return {"ok": True}

    @app.get("/health")
    async def saude():
        return {"ok": True}

    @app.get("/casos")
    async def casos():
        return {"casos": []}

    @app.post("/chat/{caso_id}")
    async def chat(caso_id: str):
        return {"resposta": "ok"}

    @app.post("/cadastro")
    async def cadastro():
        return {"ok": True}

    @app.websocket("/ws/transcribe")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_json({"ok": True})
        await websocket.close()

    app.add_middleware(ProtecaoDaApi, limitador=lambda: limitador)
    return TestClient(app)


class ChaveEntreNextEBackend(unittest.TestCase):
    def test_sem_chave_configurada_tudo_passa_como_antes(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            c = app_de_teste(Limitador(None))
            self.assertEqual(c.get("/casos").status_code, 200)

    def test_com_chave_configurada_chamada_direta_recebe_401(self):
        with _Ambiente(SOPHIA_API_SECRET=CHAVE):
            c = app_de_teste(Limitador(None))
            r = c.get("/casos?user_id=de-outra-pessoa")
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.json(), {"erro": "Acesso não autorizado."})
            self.assertEqual(c.get("/casos", headers={"X-Sophia-Chave": "chute"}).status_code, 401)
            self.assertEqual(c.get("/casos", headers={"X-Sophia-Chave": CHAVE[:-1]}).status_code, 401)
            self.assertEqual(c.get("/casos", headers={"X-Sophia-Chave": CHAVE}).status_code, 200)

    def test_raiz_e_health_seguem_abertas(self):
        with _Ambiente(SOPHIA_API_SECRET=CHAVE):
            c = app_de_teste(Limitador(None))
            self.assertEqual(c.get("/").status_code, 200)
            self.assertEqual(c.get("/health").status_code, 200)
            # /docs e /openapi.json não ficam de fora: o mapa da API também pede a chave.
            self.assertEqual(c.get("/openapi.json").status_code, 401)

    def test_websocket_sem_chave_e_recusado(self):
        with _Ambiente(SOPHIA_API_SECRET=CHAVE):
            c = app_de_teste(Limitador(None))
            with self.assertRaises(Exception):
                with c.websocket_connect("/ws/transcribe") as ws:
                    ws.receive_json()
            with c.websocket_connect("/ws/transcribe", headers={"X-Sophia-Chave": CHAVE}) as ws:
                self.assertEqual(ws.receive_json(), {"ok": True})

    def test_comparacao_em_tempo_constante(self):
        self.assertTrue(seguranca.chave_confere(CHAVE, CHAVE))
        self.assertFalse(seguranca.chave_confere("", CHAVE))
        self.assertFalse(seguranca.chave_confere("", ""))  # sem chave configurada nada "confere"


class LimiteDeUso(unittest.TestCase):
    def test_conta_por_janela_e_libera_quando_a_janela_vira(self):
        relogio = Relogio(1_000_000.0)
        limite = Limitador(None, relogio=relogio)
        import asyncio

        async def rodar():
            esperas = [await limite.consumir("x", 3, 60) for _ in range(4)]
            relogio.agora += 60
            depois = await limite.consumir("x", 3, 60)
            return esperas, depois

        esperas, depois = asyncio.run(rodar())
        self.assertEqual(esperas[:3], [0, 0, 0])
        self.assertGreater(esperas[3], 0)
        self.assertLessEqual(esperas[3], 60)
        self.assertEqual(depois, 0)

    def test_chat_tem_limite_por_usuario_e_responde_429_com_retry_after(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            c = app_de_teste(Limitador(None))
            ana = {"X-Sophia-Usuario": "ana"}
            codigos = [c.post("/chat/c1", headers=ana).status_code for _ in range(31)]
            self.assertEqual(codigos[:30], [200] * 30)
            self.assertEqual(codigos[30], 429)
            r = c.post("/chat/c1", headers=ana)
            self.assertIn("Muitas tentativas", r.json()["erro"])
            self.assertTrue(r.headers.get("Retry-After"))
            # Outra pessoa não é afetada pelo excesso da Ana.
            self.assertEqual(c.post("/chat/c1", headers={"X-Sophia-Usuario": "bia"}).status_code, 200)

    def test_cadastro_tem_limite_por_ip_do_navegador(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            c = app_de_teste(Limitador(None))
            ip = {"X-Sophia-IP": "203.0.113.9, 10.0.0.1"}
            codigos = [c.post("/cadastro", headers=ip).status_code for _ in range(6)]
            self.assertEqual(codigos, [200] * 5 + [429])
            self.assertEqual(c.post("/cadastro", headers={"X-Sophia-IP": "198.51.100.4"}).status_code, 200)

    def test_leitura_nao_tem_limite(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            c = app_de_teste(Limitador(None))
            self.assertTrue(all(c.get("/casos").status_code == 200 for _ in range(50)))

    def test_regras_cobrem_as_rotas_que_gastam_ia_ou_conferem_senha(self):
        for metodo, caminho, nome in [
            ("POST", "/entrar", "entrar"), ("POST", "/entrar/google/vincular", "google"),
            ("POST", "/cadastro", "cadastro"), ("POST", "/analise/c1", "analise"),
            ("POST", "/chat/c1/stream", "chat"), ("POST", "/pecas/c1", "minuta"),
            ("POST", "/transcribe", "transcricao"), ("POST", "/revisar-transcricao", "revisao"),
            ("POST", "/anexar-documento", "documentos"), ("POST", "/prazos/sincronizar", "djen"),
        ]:
            self.assertEqual(seguranca.regra_da_rota(metodo, caminho)[0], nome, caminho)
        # Baixar a minuta em .docx/.pdf não gera IA: fica fora do limite da minuta.
        self.assertIsNone(seguranca.regra_da_rota("POST", "/pecas/c1/p1/docx"))
        self.assertIsNone(seguranca.regra_da_rota("GET", "/chat/c1"))

    def test_banco_fora_do_ar_nao_derruba_a_api(self):
        limite = Limitador(None)
        limite.colecao = object()  # qualquer chamada ao "banco" estoura

        import asyncio
        with self.assertLogs("sophia.seguranca", "ERROR"):
            self.assertEqual(asyncio.run(limite.consumir("x", 1, 60)), 0)


class ProtecoesNoMain(unittest.TestCase):
    def setUp(self):
        import main

        self.main = main
        originais = (main.users_collection, main.case_collection, main._ler_users_arquivo,
                     main._ler_cases_arquivo, main.limitador, main.mongo_client)
        main.mongo_client = None  # o /health não pinga o MongoDB do .env
        main.users_collection = None
        main.case_collection = None
        main.limitador = Limitador(None)  # nunca o MongoDB do .env
        hash_ = bcrypt.hashpw(b"senha-certa-123", bcrypt.gensalt(4)).decode()
        main._ler_users_arquivo = lambda: [{"_id": "u1", "name": "Ana", "email": "ana@ex.com",
                                            "password_hash": hash_}]
        main._ler_cases_arquivo = lambda: []

        def restaurar():
            (main.users_collection, main.case_collection, main._ler_users_arquivo,
             main._ler_cases_arquivo, main.limitador, main.mongo_client) = originais
        self.addCleanup(restaurar)
        self.c = TestClient(main.app)

    def entrar(self, senha, ip="203.0.113.1"):
        return self.c.post("/entrar", json={"email": "ana@ex.com", "senha": senha}, headers={"X-Sophia-IP": ip})

    def test_conta_trava_depois_de_10_senhas_erradas_de_qualquer_ip(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            for tentativa in range(10):
                r = self.entrar("errada", ip=f"198.51.100.{tentativa}")  # robô trocando de IP
                self.assertEqual(r.status_code, 401)
            r = self.entrar("senha-certa-123", ip="192.0.2.50")
            self.assertEqual(r.status_code, 429)  # nem a senha certa passa até a janela virar
            self.assertIn("Muitas tentativas", r.json()["erro"])

    def test_senha_certa_entra_e_email_inexistente_responde_igual(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            self.assertEqual(self.entrar("senha-certa-123").status_code, 200)
            r = self.c.post("/entrar", json={"email": "ninguem@ex.com", "senha": "x"})
            self.assertEqual((r.status_code, r.json()), (401, {"erro": "Email ou senha inválidos."}))

    def test_objeto_no_lugar_de_texto_vira_400_e_nao_consulta_nada(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            for rota, corpo in [
                ("/casos", {"user_id": {"$ne": None}, "caso_id": "c1", "title": "t", "client_name": "c",
                            "legal_area": "trabalhista"}),
                ("/salvar-transcricao", {"user_id": {"$gt": ""}, "texto": "relato"}),
                ("/salvar-documento", {"user_id": "u1", "caso_id": {"$ne": ""}, "tipo": "txt", "texto": "x" * 30}),
            ]:
                r = self.c.post(rota, json=corpo)
                self.assertEqual((r.status_code, r.json()), (400, {"erro": "Dados inválidos."}), rota)
            r = self.c.patch("/casos/c1", json={"user_id": "u1", "folder": {"$ne": ""}})
            self.assertEqual(r.status_code, 400)

    def test_upload_confere_extensao_tamanho_e_conteudo_real_do_arquivo(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            def enviar(nome, conteudo):
                return self.c.post("/anexar-documento", data={"user_id": "u1", "caso_id": "c1"},
                                   files={"arquivo": (nome, conteudo)})
            r = enviar("virus.exe", b"MZ\x90\x00")
            self.assertEqual(r.status_code, 415)
            r = enviar("contrato.pdf", b"<script>alert(1)</script> nao sou um pdf")  # extensão mentindo
            self.assertEqual(r.status_code, 400)
            self.assertIn("não parece ser um PDF", r.json()["erro"])
            r = enviar("grande.pdf", b"%PDF" + b"0" * (15 * 1024 * 1024))
            self.assertEqual(r.status_code, 413)

    def test_backend_nao_aceita_navegador_de_outro_site(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            r = self.c.options("/casos", headers={"Origin": "https://site-malicioso.example",
                                                  "Access-Control-Request-Method": "GET"})
            self.assertNotIn("access-control-allow-origin", {k.lower() for k in r.headers})

    def test_health_diz_se_a_protecao_esta_ligada_sem_detalhes_do_banco(self):
        with _Ambiente(SOPHIA_API_SECRET=None):
            self.assertEqual(self.c.get("/health").json()["protecao_api"], "desligada")
        with _Ambiente(SOPHIA_API_SECRET=CHAVE):
            self.assertEqual(self.c.get("/health").json()["protecao_api"], "ligada")
            self.assertEqual(self.c.get("/casos?user_id=u1").status_code, 401)


if __name__ == "__main__":
    unittest.main()
