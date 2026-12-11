"""Start the private local search interface without Docker."""
from pathlib import Path
import argparse
import os
import secrets
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def prepare_key(path):
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("A chave não pode ser um link simbólico.")
    if not path.exists():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    details = path.stat()
    if not stat.S_ISREG(details.st_mode) or details.st_nlink != 1:
        raise ValueError("O arquivo da chave precisa ser regular e exclusivo.")
    if os.name != "nt" and details.st_mode & 0o077:
        raise ValueError("A chave deve ter permissão 600. Guarde-a na pasta pessoal do Linux.")
    value = path.read_text(encoding="utf-8").strip()
    if len(value) < 24 or len(value) > 512:
        raise ValueError("Chave de acesso inválida; preserve o arquivo e confira a configuração.")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description="Abrir a interface de pesquisa e exportação da base unificada.")
    parser.add_argument("--database", type=Path, help="Base unificada da pesquisa de pessoas.")
    parser.add_argument("--index", type=Path)
    parser.add_argument("--acervo-database", type=Path, help="SQLite do acervo para análise por fonte_id; somente leitura.")
    parser.add_argument("--acervo-index", type=Path, help="Índice separado do acervo; padrão: NOME_Pesquisa.sqlite ao lado da base.")
    parser.add_argument("--acervo-scan", action="store_true", help="Permitir a varredura lenta em vez da busca indexada; uso explícito.")
    parser.add_argument("--acervo-only", action="store_true", help="Abrir somente a análise por fontes, sem índice de pessoas.")
    parser.add_argument("--key-file", type=Path, default=Path.home() / ".config" / "leitor-dados" / "portal.key")
    parser.add_argument("--api-key-file", type=Path,
                        help="Chave independente para integracoes; padrao: portal-api.key ao lado da chave do site.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("A porta precisa estar entre 1 e 65535.")
    if not args.database and not args.acervo_database:
        parser.error("Informe --database ou --acervo-database.")
    if args.acervo_only and not args.acervo_database:
        parser.error("--acervo-only exige --acervo-database.")
    if (args.acervo_index or args.acervo_scan) and not args.acervo_database:
        parser.error("--acervo-index e --acervo-scan exigem --acervo-database.")
    if args.acervo_index and args.acervo_scan:
        parser.error("Escolha --acervo-index ou --acervo-scan.")
    try:
        key = prepare_key(args.key_file)
        api_key_file = args.api_key_file or args.key_file.with_name(args.key_file.stem + '-api' + args.key_file.suffix)
        integration_key = prepare_key(api_key_file)
        import uvicorn
        from leitor_dados.portal_gateway import create_portal_gateway
        app = create_portal_gateway(database=args.database, index=args.index, api_key=key,
                                integration_key=integration_key,
                                acervo_database=args.acervo_database,
                                acervo_index=args.acervo_index, acervo_scan=args.acervo_scan,
                                search_enabled=bool(args.database) and not args.acervo_only)
        print(f"Interface: http://{args.host}:{args.port}", flush=True)
        print(f"Autenticacao da API: POST http://{args.host}:{args.port}/api/portal/session", flush=True)
        if args.database and not args.acervo_only:
            print(f"API de pessoas: POST http://{args.host}:{args.port}/api/portal/search", flush=True)
        if args.acervo_database:
            print(f"API do acervo: POST http://{args.host}:{args.port}/api/portal/acervo/search", flush=True)
        print("Colecao para Insomnia: config/portal-insomnia.example.json", flush=True)
        print(f"Chave de acesso guardada em: {args.key_file}", flush=True)
        print(f"Chave X-API-Key para Insomnia guardada em: {api_key_file}", flush=True)
        uvicorn.run(app, host=args.host, port=args.port, access_log=False, proxy_headers=False, log_level="warning")
    except (OSError, ValueError, ImportError):
        print("Não foi possível iniciar. Confira as dependências do portal, a chave e as permissões.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
