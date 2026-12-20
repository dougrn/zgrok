#!/usr/bin/env python3
"""
zgrok - Cliente CLI de Túnel Reverso Pessoal
Conecta à VPS e encaminha o tráfego externo para a porta local.
Exemplo de uso:
    python zgrok.py http 3000
    python zgrok.py tcp 5432
    python zgrok.py 3000
"""

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from datetime import datetime
from typing import Optional
import aiohttp

# Configurar suporte a cores ANSI e UTF-8 no Windows
def setup_windows_console():
    if os.name == "nt":
        # 1. Colorama faz a conversão direta de ANSI para chamadas do console Win32
        try:
            import colorama
            colorama.init(autoreset=False)
        except Exception:
            pass

        # 2. Habilitar Virtual Terminal Processing no Windows
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            hStdOut = kernel32.GetStdHandle(-11)
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(hStdOut, ctypes.byref(mode)):
                mode.value |= 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                kernel32.SetConsoleMode(hStdOut, mode)
        except Exception:
            pass

        # 3. Forçar codificação UTF-8
        try:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

setup_windows_console()

def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")

# Configurações padrão do cliente
DEFAULT_CONFIG = {
    "server_ws_url": "ws://127.0.0.1:8080/zgrok-ws",
    "auth_token": "",
    "default_local_host": "127.0.0.1",
    "request_timeout": 300
}

def parse_timeout(value) -> Optional[float]:
    """Converte o timeout configurado em segundos (<= 0 ou None = sem timeout)."""
    if value is None or value == "":
        return None
    val = float(value)
    return None if val <= 0 else val

def get_possible_config_paths():
    """Retorna locais prováveis onde o config.json pode estar."""
    exe_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    current_dir = os.path.dirname(os.path.abspath(__file__))
    parent_dir = os.path.dirname(current_dir)
    user_home = os.path.expanduser("~")
    
    return [
        os.path.join(exe_dir, "config.json"),
        os.path.join(os.getcwd(), "config.json"),
        os.path.join(parent_dir, "config.json"),
        os.path.join(current_dir, "config.json"),
        os.path.join(user_home, ".zgrok", "config.json")
    ]

def load_config() -> dict:
    cfg = DEFAULT_CONFIG.copy()
    for path in get_possible_config_paths():
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    cfg.update(loaded)
                    return cfg
            except Exception as e:
                pass
    return cfg

# Estilos ANSI para terminal limpo e moderno
class Colors:
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    MAGENTA = "\033[95m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"

def format_status(status_code: int) -> str:
    if 200 <= status_code < 300:
        return f"{Colors.GREEN}{status_code} OK{Colors.RESET}"
    elif 300 <= status_code < 400:
        return f"{Colors.YELLOW}{status_code}{Colors.RESET}"
    elif 400 <= status_code < 500:
        return f"{Colors.RED}{status_code}{Colors.RESET}"
    else:
        return f"{Colors.RED}{Colors.BOLD}{status_code}{Colors.RESET}"

def log_request(method: str, path: str, status: int, duration_ms: float):
    now = datetime.now().strftime("%H:%M:%S")
    status_fmt = format_status(status)
    method_color = Colors.CYAN if method in ("GET", "HEAD") else Colors.MAGENTA
    print(f"{Colors.DIM}[{now}]{Colors.RESET} {method_color}{method:<6}{Colors.RESET} {path:<40} {status_fmt} {Colors.DIM}({duration_ms:.1f}ms){Colors.RESET}")

async def handle_request(req_data: dict, local_base: str, session: aiohttp.ClientSession, ws: aiohttp.ClientWebSocketResponse):
    """Encaminha a requisição recebida da VPS para o serviço local e devolve a resposta."""
    request_id = req_data.get("request_id")
    method = req_data.get("method", "GET")
    path = req_data.get("path", "/")
    headers = req_data.get("headers", {})
    body_b64 = req_data.get("body_b64", "")

    raw_body = base64.b64decode(body_b64) if body_b64 else None

    target_url = f"{local_base}{path}"
    start_time = time.time()

    try:
        async with session.request(
            method=method,
            url=target_url,
            headers=headers,
            data=raw_body,
            allow_redirects=False
        ) as resp:
            # Se deu 404 e o path tem prefixo de pasta adicionado pelo Apache (ex: /pasta/api/stats)
            # Tenta automaticamente sem o prefixo (ex: /api/stats)
            if resp.status == 404 and path.count("/") >= 2:
                parts = path.lstrip("/").split("/", 1)
                if len(parts) == 2:
                    fallback_path = "/" + parts[1]
                    fallback_url = f"{local_base}{fallback_path}"
                    async with session.request(
                        method=method,
                        url=fallback_url,
                        headers=headers,
                        data=raw_body,
                        allow_redirects=False
                    ) as fb_resp:
                        if fb_resp.status != 404:
                            resp_body = await fb_resp.read()
                            duration_ms = (time.time() - start_time) * 1000
                            resp_b64 = base64.b64encode(resp_body).decode("utf-8") if resp_body else ""
                            res_headers = dict(fb_resp.headers)
                            log_request(method, fallback_path, fb_resp.status, duration_ms)
                            await ws.send_json({
                                "type": "response",
                                "request_id": request_id,
                                "status": fb_resp.status,
                                "headers": res_headers,
                                "body_b64": resp_b64
                            })
                            return

            resp_body = await resp.read()
            duration_ms = (time.time() - start_time) * 1000
            resp_b64 = base64.b64encode(resp_body).decode("utf-8") if resp_body else ""
            res_headers = dict(resp.headers)

            log_request(method, path, resp.status, duration_ms)

            await ws.send_json({
                "type": "response",
                "request_id": request_id,
                "status": resp.status,
                "headers": res_headers,
                "body_b64": resp_b64
            })
    except Exception as e:
        duration_ms = (time.time() - start_time) * 1000
        log_request(method, path, 502, duration_ms)
        print(f"    {Colors.RED}└─ Erro ao conectar ao servidor local: {e}{Colors.RESET}")

        await ws.send_json({
            "type": "response",
            "request_id": request_id,
            "status": 502,
            "headers": {"Content-Type": "text/plain; charset=utf-8"},
            "body_b64": base64.b64encode(f"502 Bad Gateway: falha ao conectar no host local ({e})".encode("utf-8")).decode("utf-8")
        })

TCP_CHUNK_SIZE = 65536

def log_tcp_event(event: str, conn_id: str, detail: str = ""):
    now = datetime.now().strftime("%H:%M:%S")
    color = Colors.GREEN if event == "OPEN" else (Colors.YELLOW if event == "CLOSE" else Colors.RED)
    extra = f" {Colors.DIM}{detail}{Colors.RESET}" if detail else ""
    print(f"{Colors.DIM}[{now}]{Colors.RESET} {color}{event:<6}{Colors.RESET} conn={conn_id}{extra}")

async def close_local_tcp(conns: dict, conn_id: str, ws: aiohttp.ClientWebSocketResponse, notify_server: bool = False):
    conn = conns.pop(conn_id, None)
    if not conn:
        return

    task: Optional[asyncio.Task] = conn.get("task")
    if task and task is not asyncio.current_task() and not task.done():
        task.cancel()

    writer: Optional[asyncio.StreamWriter] = conn.get("writer")
    if writer and not writer.is_closing():
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass

    if notify_server and not ws.closed:
        try:
            await ws.send_json({"type": "tcp_close", "conn_id": conn_id})
        except Exception:
            pass

    duration_ms = (time.time() - conn.get("started_at", time.time())) * 1000
    log_tcp_event("CLOSE", conn_id, f"({conn.get('remote', '')} | {duration_ms:.1f}ms)")

async def open_local_tcp(conn_id: str, remote: str, local_host: str, local_port: int, conns: dict, ws: aiohttp.ClientWebSocketResponse):
    try:
        reader, writer = await asyncio.open_connection(local_host, local_port)
    except Exception as e:
        log_tcp_event("ERROR", conn_id, f"Falha ao conectar em {local_host}:{local_port}: {e}")
        if not ws.closed:
            try:
                await ws.send_json({"type": "tcp_close", "conn_id": conn_id})
            except Exception:
                pass
        return

    conns[conn_id] = {
        "writer": writer,
        "remote": remote,
        "started_at": time.time(),
        "task": None
    }
    log_tcp_event("OPEN", conn_id, f"origem={remote} -> {local_host}:{local_port}")

    try:
        await ws.send_json({"type": "tcp_open_ok", "conn_id": conn_id})
    except Exception:
        await close_local_tcp(conns, conn_id, ws, notify_server=False)
        return

    async def pump_local_to_ws():
        try:
            while True:
                data = await reader.read(TCP_CHUNK_SIZE)
                if not data or ws.closed:
                    break
                await ws.send_json({
                    "type": "tcp_data",
                    "conn_id": conn_id,
                    "data_b64": base64.b64encode(data).decode("ascii")
                })
        except asyncio.CancelledError:
            return
        except Exception:
            pass
        finally:
            await close_local_tcp(conns, conn_id, ws, notify_server=True)

    task = asyncio.create_task(pump_local_to_ws())
    if conn_id in conns:
        conns[conn_id]["task"] = task

async def run_tcp_tunnel(port: int, local_host: str, server_ws: str, token: str, requested_id: str = "", remote_port: int = 0):
    local_base = f"tcp://{local_host}:{port}"
    reconnect_delay = 3

    params = ["mode=tcp"]
    if token:
        params.append(f"token={token}")
    if requested_id:
        params.append(f"id={requested_id}")
    if remote_port and remote_port > 0:
        params.append(f"port={remote_port}")
    full_ws_url = f"{server_ws}?{'&'.join(params)}"

    while True:
        conns = {}
        try:
            print(f"\n{Colors.DIM}[*] Conectando ao servidor zgrok TCP ({server_ws})...{Colors.RESET}")
            async with aiohttp.ClientSession() as http_client:
                async with http_client.ws_connect(full_ws_url, heartbeat=15.0) as ws:
                    init_msg = await ws.receive_json(timeout=10.0)
                    if init_msg.get("type") == "error":
                        print(f"{Colors.RED}[!] Erro do servidor: {init_msg.get('message')}{Colors.RESET}")
                        return

                    tunnel_id = init_msg.get("tunnel_id", "")
                    public_url = init_msg.get("public_url", "")

                    clear_screen()
                    print(f"{Colors.CYAN}{Colors.BOLD}zgrok{Colors.RESET} - Túnel Reverso Pessoal {Colors.YELLOW}[TCP]{Colors.RESET}\n")
                    print(f"  {Colors.BOLD}Status:{Colors.RESET}        {Colors.GREEN}[Online]{Colors.RESET}")
                    print(f"  {Colors.BOLD}Túnel ID:{Colors.RESET}      {Colors.YELLOW}{tunnel_id}{Colors.RESET}")
                    print(f"  {Colors.BOLD}Forwarding:{Colors.RESET}    {Colors.GREEN}{Colors.BOLD}{public_url}{Colors.RESET} -> {Colors.CYAN}{local_base}{Colors.RESET}")
                    print(f"  {Colors.BOLD}Servidor VPS:{Colors.RESET}  {server_ws}")
                    print(f"\n{Colors.DIM}{'-' * 70}{Colors.RESET}")
                    print(f"{Colors.BOLD}{'HORA':<10} {'EVENTO':<7} {'DETALHES'}{Colors.RESET}")
                    print(f"{Colors.DIM}{'-' * 70}{Colors.RESET}")

                    try:
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                payload = json.loads(msg.data)
                                msg_type = payload.get("type")
                                conn_id = payload.get("conn_id")

                                if msg_type == "tcp_open" and conn_id:
                                    asyncio.create_task(
                                        open_local_tcp(
                                            conn_id=conn_id,
                                            remote=payload.get("remote", ""),
                                            local_host=local_host,
                                            local_port=port,
                                            conns=conns,
                                            ws=ws
                                        )
                                    )
                                elif msg_type == "tcp_data" and conn_id:
                                    conn = conns.get(conn_id)
                                    if conn:
                                        data_b64 = payload.get("data_b64", "")
                                        if data_b64:
                                            writer: asyncio.StreamWriter = conn["writer"]
                                            if not writer.is_closing():
                                                try:
                                                    writer.write(base64.b64decode(data_b64))
                                                    await writer.drain()
                                                except Exception:
                                                    await close_local_tcp(conns, conn_id, ws, notify_server=True)
                                elif msg_type == "tcp_close" and conn_id:
                                    await close_local_tcp(conns, conn_id, ws, notify_server=False)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                    finally:
                        for cid in list(conns.keys()):
                            await close_local_tcp(conns, cid, ws, notify_server=False)

        except aiohttp.ClientConnectorError as e:
            print(f"{Colors.RED}[!] Falha de conexão com a VPS: {e}{Colors.RESET}")
        except asyncio.TimeoutError:
            print(f"{Colors.RED}[!] Timeout de comunicação com o servidor.{Colors.RESET}")
        except Exception as e:
            print(f"{Colors.RED}[!] Conexão interrompida: {e}{Colors.RESET}")

        print(f"{Colors.DIM}[*] Tentando reconectar em {reconnect_delay} segundos... (Ctrl+C para sair){Colors.RESET}")
        await asyncio.sleep(reconnect_delay)

async def run_tunnel(port: int, local_host: str, server_ws: str, token: str, requested_id: str = "", request_timeout: Optional[float] = 300.0):
    local_base = f"http://{local_host}:{port}"
    reconnect_delay = 3

    params = []
    if token:
        params.append(f"token={token}")
    if requested_id:
        params.append(f"id={requested_id}")
    params.append(f"timeout={'0' if request_timeout is None else f'{request_timeout:g}'}")
    query = f"?{'&'.join(params)}" if params else ""
    full_ws_url = f"{server_ws}{query}"

    client_timeout = aiohttp.ClientTimeout(total=request_timeout)
    timeout_label = "Ilimitado" if request_timeout is None else f"{request_timeout:g}s"

    while True:
        try:
            print(f"\n{Colors.DIM}[*] Conectando ao servidor zgrok ({server_ws})...{Colors.RESET}")
            async with aiohttp.ClientSession(timeout=client_timeout) as http_client:
                async with http_client.ws_connect(full_ws_url, heartbeat=15.0) as ws:
                    init_msg = await ws.receive_json(timeout=10.0)
                    if init_msg.get("type") == "error":
                        print(f"{Colors.RED}[!] Erro do servidor: {init_msg.get('message')}{Colors.RESET}")
                        return

                    tunnel_id = init_msg.get("tunnel_id", "")
                    public_url = init_msg.get("public_url", "")

                    # Renderizar painel no estilo ngrok com suporte nativo
                    clear_screen()
                    print(f"{Colors.CYAN}{Colors.BOLD}zgrok{Colors.RESET} - Túnel Reverso Pessoal\n")
                    print(f"  {Colors.BOLD}Status:{Colors.RESET}        {Colors.GREEN}[Online]{Colors.RESET}")
                    print(f"  {Colors.BOLD}Túnel ID:{Colors.RESET}      {Colors.YELLOW}{tunnel_id}{Colors.RESET}")
                    print(f"  {Colors.BOLD}Forwarding:{Colors.RESET}    {Colors.GREEN}{Colors.BOLD}{public_url}{Colors.RESET} -> {Colors.CYAN}{local_base}{Colors.RESET}")
                    print(f"  {Colors.BOLD}Servidor VPS:{Colors.RESET}  {server_ws}")
                    print(f"  {Colors.BOLD}Timeout:{Colors.RESET}       {timeout_label}")
                    print(f"\n{Colors.DIM}{'-' * 70}{Colors.RESET}")
                    print(f"{Colors.BOLD}{'HORA':<10} {'METODO':<7} {'PATH':<38} {'STATUS':<14} {'DURACAO'}{Colors.RESET}")
                    print(f"{Colors.DIM}{'-' * 70}{Colors.RESET}")

                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(msg.data)
                            if payload.get("type") == "request":
                                asyncio.create_task(
                                    handle_request(payload, local_base, http_client, ws)
                                )
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break

        except aiohttp.ClientConnectorError as e:
            print(f"{Colors.RED}[!] Falha de conexão com a VPS: {e}{Colors.RESET}")
        except asyncio.TimeoutError:
            print(f"{Colors.RED}[!] Timeout de comunicação com o servidor.{Colors.RESET}")
        except Exception as e:
            print(f"{Colors.RED}[!] Conexão interrompida: {e}{Colors.RESET}")

        print(f"{Colors.DIM}[*] Tentando reconectar em {reconnect_delay} segundos... (Ctrl+C para sair){Colors.RESET}")
        await asyncio.sleep(reconnect_delay)

def parse_args():
    parser = argparse.ArgumentParser(
        description="zgrok - Túnel reverso pessoal (alternativa ngrok)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exemplos:\n  zgrok http 3000\n  zgrok tcp 5432\n  zgrok tcp 5432 --remote-port 20001\n  zgrok 3000"
    )

    parser.add_argument("protocol_or_port", help="Protocolo ('http' ou 'tcp') ou porta local diretamente (ex: 3000)")
    parser.add_argument("port", nargs="?", type=int, default=None, help="Porta local quando o protocolo é informado (ex: 3000)")
    parser.add_argument("--host", default=None, help="Host local de destino (padrão: 127.0.0.1)")
    parser.add_argument("--server", default=None, help="Endereço WebSocket do servidor zgrok (ex: wss://meudominio.com/zgrok-ws)")
    parser.add_argument("--token", default=None, help="Token de autenticação configurado no servidor")
    parser.add_argument("--id", default="", help="ID customizado para o túnel (opcional, por padrão é gerado automaticamente)")
    parser.add_argument("--remote-port", type=int, default=0, help="Porta pública desejada na VPS no modo tcp (0 = automática)")
    parser.add_argument("--timeout", type=float, default=None, help="Timeout por requisição em segundos no modo http (padrão: 300; use 0 para ilimitado)")

    return parser.parse_args()

def main():
    args = parse_args()
    config = load_config()

    mode = "http"
    if args.protocol_or_port.isdigit():
        local_port = int(args.protocol_or_port)
    elif args.protocol_or_port.lower() in ("http", "tcp") and args.port is not None:
        mode = args.protocol_or_port.lower()
        local_port = args.port
    else:
        print(f"{Colors.RED}Erro: Protocolo ou porta local inválida.{Colors.RESET}")
        print("Uso correto: zgrok http 3000  OU  zgrok tcp 5432  OU  zgrok 3000")
        sys.exit(1)

    local_host = args.host or config.get("default_local_host", "127.0.0.1")
    server_ws = args.server or config.get("server_ws_url", "ws://127.0.0.1:8080/zgrok-ws")
    token = args.token if args.token is not None else config.get("auth_token", "")

    if mode == "tcp":
        try:
            asyncio.run(run_tcp_tunnel(
                port=local_port,
                local_host=local_host,
                server_ws=server_ws,
                token=token,
                requested_id=args.id,
                remote_port=args.remote_port
            ))
        except KeyboardInterrupt:
            print(f"\n{Colors.YELLOW}[*] zgrok encerrado.{Colors.RESET}")
        return

    raw_timeout = args.timeout if args.timeout is not None else config.get("request_timeout", 300)
    try:
        request_timeout = parse_timeout(raw_timeout)
    except (TypeError, ValueError):
        print(f"{Colors.RED}Erro: Timeout inválido ({raw_timeout}). Informe um número em segundos (ou 0 para ilimitado).{Colors.RESET}")
        sys.exit(1)

    try:
        asyncio.run(run_tunnel(
            port=local_port,
            local_host=local_host,
            server_ws=server_ws,
            token=token,
            requested_id=args.id,
            request_timeout=request_timeout
        ))
    except KeyboardInterrupt:
        print(f"\n{Colors.YELLOW}[*] zgrok encerrado.{Colors.RESET}")

if __name__ == "__main__":
    main()
