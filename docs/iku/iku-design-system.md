# Sistema visual partilhado do Iku

## Contrato atual

Os dados de apresentação partilhados vivem em `iku-portal/src/data`:

- `design-tokens.json` é a fonte visual da marca. O gerador `iku-portal/scripts/generate-design-tokens.mjs` produz CSS para o portal e cores/dimensões Android. A versão 3 inclui cores semânticas de fundo, superfície, texto, marca, sucesso, atenção e erro.
- `navigation.json` define chaves, rótulos, destinos e ordem. O portal consome `portalOrder`; Android lê o mesmo JSON como asset e consome `androidOrder`.
- `services.json` define nomes, descrições, ações, portas e visibilidade. O portal e a app Android filtram o mesmo catálogo por plataforma.

O build Android já liga a geração de tokens a `preBuild` e inclui `iku-portal/src/data` como pasta de assets. O portal gera os mesmos tokens antes de `dev`, `build` e `start`. A fonte pode ser alterada uma vez e os alvos CSS/XML são regenerados.

## Alterações desta auditoria

Adotei tokens existentes e o novo token `danger` nos ecrãs Android de início/estado, perfil/notificações, impressora, câmaras e atalhos de serviços. O drawer/admin web de sessões, utilizadores e tokens API usa agora as variáveis CSS de marca, superfícies, linhas, texto e atenção, em vez de repetir valores hexadecimais.

Os componentes de cada plataforma continuam nativos: React/CSS no portal e XML/Kotlin no Android. Isto mantém acessibilidade e adaptação próprias de cada ecrã, enquanto cores e catálogos vêm da fonte comum.

## Lacunas em relação ao objetivo multiplataforma

- O portal expõe 11 secções e Android 5 destinos; várias áreas web (dispositivos, definições, transferências, versões, sessões, segurança e administração) ainda não têm ecrã Android equivalente.
- Os schemas JSON cobrem tokens e catálogo, mas ainda não descrevem layouts/templates, estados, permissões, acessibilidade ou comportamento de componentes.
- Persistem cores intencionais fora dos tokens em ilustrações, estados de serviço específicos e outros componentes; a adoção global não está completa.
- Não há renderer comum para Windows, Linux, macOS, iOS ou C++/Lua, nem um editor visual. O sistema atual é a base de dados JSON partilhada entre portal e Android, não o construtor visual multiplataforma pedido.

## Próxima sequência de trabalho

1. Completar a migração dos ecrãs e componentes para tokens semânticos e documentar variantes, estados, espaçamento e acessibilidade.
2. Evoluir o catálogo de navegação para declarar grupos e secções por capacidade, mantendo cada cliente a sua composição adequada a ecrã grande ou mobile.
3. Definir um schema versionado para templates e componentes antes de adicionar novos renderers. Gerar artefactos a partir dos mesmos dados; não duplicar regras de permissões nos clientes.
4. Construir um editor visual só depois dos schemas e contratos de componente estabilizarem, para que alterações feitas no editor possam ser validadas e reproduzidas.

Não foi introduzido Lua ou C++ nesta etapa: não existe ainda um runtime multiplataforma definido para executar esses templates.

## Verificação de build — 2026-11-30 16:38 Europe/Paris

`npm run build` concluiu o build de produção do portal, incluindo compilação Next.js, TypeScript e geração de páginas. No Android, `:app:compileModernDebugKotlin`, `:app:compileLegacyDebugKotlin` e `:app:compileSlateDebugKotlin` concluíram com `BUILD SUCCESSFUL`, incluindo a geração e compilação dos recursos XML. `git diff --check`, a geração de tokens e a leitura dos JSON/XML alterados passaram. Não foram executadas suites de testes nem foi instalada uma APK no Redmi.
