# Dados e credenciais

O repositório contém código, documentação, configurações de exemplo e dados fictícios. Os endereços dos exemplos usam o domínio reservado `example.invalid`. As chaves presentes nos testes são constantes sintéticas e não são credenciais de implantação.

Cada instalação gera suas próprias credenciais em `secrets/`. Nunca publicar esses arquivos, variantes de `.env`, bancos, fontes de importação, arquivos compactados, logs ou relatórios contendo dados reais. Os diretórios `data/`, `inputs/`, `results/`, `.leitor/`, `secrets/` e `dist/` ficam fora do Git.

O portal independente guarda sua chave em `~/.config/leitor-dados/portal.key`, fora do HD de dados, e usa uma sessão local com cookie HttpOnly. O índice de pesquisa também contém registros privados; preserve-o como os demais bancos. A configuração padrão atende somente em `127.0.0.1`, com acesso remoto pelo túnel SSH descrito no manual do portal.

O ponto de entrada `scripts/servir_portal.py` inicia uma camada web e um gateway de integração na mesma porta. O navegador usa somente `POST /web/portal` por meio de `static/api-helper.js`; o backend encaminha operações à aplicação privada via ASGI, sem outro listener TCP. O registro fechado em `portal_api_helper.py` valida `acao` e `dados`; o cliente não escolhe URL, método HTTP, SQL ou arquivo de origem. Autenticação, limites de consulta, regras de visibilidade e SQLite continuam na aplicação privada. Não existe cookie jar compartilhado entre requisições. As sessões web são assinadas pelo servidor, com nome/caminho distintos dos cookies da integração.

O Insomnia usa `POST /api/portal` com `X-API-Key` em todas as chamadas e uma sessão obtida pela operação `auth.entrar`. A chave independente fica em `~/.config/leitor-dados/portal-api.key`, com geração privada e validação de permissões equivalentes à chave do site. Ela não é enviada ao HTML/JavaScript, nem aceita no login do site. As chaves precisam ser diferentes. A factory `portal_api.create_portal_app` representa o serviço privado; para executar o portal com essa separação, use o ponto de entrada acima.

Os endereços usados pelo navegador continuam visíveis nas ferramentas de rede. Isso é esperado: esconder URLs não é a fronteira de segurança. Os controles são conferidos no backend, conforme a orientação da [OWASP sobre segurança no frontend](https://cheatsheetseries.owasp.org/cheatsheets/Web_Frontend_Security_Cheat_Sheet.html). O cliente pode alterar seus filtros, mas não ganha autorização nem acesso a arquivos com isso.

O `.gitignore` também bloqueia extensões comuns de dados e credenciais, liberando apenas exemplos conhecidos. Configurações da empresa devem ser copiadas a partir dos modelos `*.example.json` e mantidas fora do versionamento. Exclusões não substituem a revisão do conteúdo preparado para cada commit; arquivos já rastreados continuam sendo versionados.

Antes de publicar alterações, conferir `git diff --cached` e `git diff --cached --name-only`. Se uma credencial real for exposta, revogá-la ou rotacioná-la; removê-la apenas do arquivo atual não a remove do histórico.

A API inicia vinculada ao endereço local no exemplo Docker. Preparar TLS/VPN e o controle de acesso adequado antes de disponibilizar dados reais remotamente. A publicação do código não publica o acervo de uma instalação.
