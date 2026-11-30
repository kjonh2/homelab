# Templates partilhados da interface Iku

## Catálogo de navegação

`iku-portal/src/data/navigation.json` é a fonte única para nomes, ícones e ordem da navegação do portal e da aplicação Android. O portal importa o JSON diretamente. O build Android inclui a mesma pasta como asset e `MainActivity` cria a barra inferior a partir de `androidOrder`.

Os três destinos comuns estão na mesma ordem relativa nas duas interfaces: Início, Serviços e Perfil. Impressora e Ficheiros são destinos nativos Android; Painel, Dispositivos, Configurações, Transferências, Versões, Sessões, Segurança e Administração são destinos web. `adminOnly` controla a apresentação do link de Administração conforme o papel da sessão.

Para alterar a ordem, edita `portalOrder` ou `androidOrder`. Para alterar um rótulo comum, edita o campo `label` do item. As propriedades em `portal` definem o caminho, o ícone Lucide e a descrição web; as propriedades em `android` ligam o item a um ID, drawable e destino Fragment já existente. Novos destinos Android requerem também o mapeamento correspondente em `MainActivity.kt`.

## Catálogo comum de serviços

`iku-portal/src/data/services.json` é consumido pelo portal (`src/lib/services.ts`) e pelo Android (`ServiceCatalog`). Cada definição guarda nome, descrição, ícone semântico, porta e visibilidade por plataforma. Os dois clientes derivam os links privados da mesma porta; o Android conserva o hostname Tailscale definido pelo utilizador. As sondas Kubernetes ficam num mapa server-only em `services.ts`, sem serem copiadas para o APK ou para o catálogo público. `services.schema.json` descreve o formato deste catálogo.

## Tokens visuais partilhados

`iku-portal/src/data/design-tokens.json` guarda cores, fontes, escala tipográfica, espaçamento e raios. `design-tokens.schema.json` declara a forma e os limites dos valores; o gerador também rejeita cores malformadas e dimensões não inteiras ou fora do intervalo. `npm run generate:design-tokens` gera `iku-portal/src/app/design-tokens.generated.css` e `android/app/src/main/res/values/iku_design_tokens.generated.xml`. Os hooks npm correm o gerador antes de `dev`, `build` e `start`; o `preBuild` Gradle também o executa.

O fundo, superfícies, texto, texto secundário, borda e cores primária/positiva/de atenção do Android apontam para os recursos gerados. A vista Android de estado usa a escala de títulos, corpo e legendas, e o espaçamento comum; cartões e blocos selecionados partilham raios. O CSS do portal usa o token de corpo, espaçamento da navegação e raio do perfil. O portal consome as mesmas cores e dimensões como variáveis CSS.

## Estado e próximos passos

Esta fatia partilha navegação, serviços e tokens, não todo o design system. Ainda há valores inline e componentes específicos em CSS/React e layouts Android; os dados não são um renderer de ecrãs. Um formato universal para templates, adaptadores nativos, tipografia Android incorporada e saídas para C++, Lua, Windows, Linux, macOS e iOS continuam por implementar. Não tratar o JSON como renderer universal até existirem esses adaptadores e validações.

## Verificação desta alteração

- `npm run build` em `iku-portal` passou, incluindo TypeScript, geração de tokens e geração das páginas.
- `gradlew.bat assembleModernDebug assembleLegacyDebug assembleSlateDebug` passou para as três variantes Android, incluindo a geração dos recursos de cor partilhados.
- O gerador também emite escala tipográfica, espaçamento e raios para CSS e recursos `dimen` Android; o esquema JSON e a validação do gerador cobrem estes grupos.
- O APK moderno contém `assets/navigation.json`; a leitura ZIP confirmou as duas listas de ordem.
- A app não foi instalada nem testada no Redmi nesta alteração.
- Revalidação em 2026-11-30 10:51 Europe/Paris: `Draft202012Validator` aceitou o esquema e os dados; `npm run build` e `gradlew.bat assembleModernDebug assembleLegacyDebug assembleSlateDebug` passaram após a inclusão dos novos tokens.
- O catálogo de serviços agora é lido pelo portal e pelo APK. A compilação confirma a importação TypeScript e o carregamento do asset Android; as portas e descrições já não são duplicadas nos dois clientes.
- Revalidação em 2026-11-30 10:58 Europe/Paris: os esquemas JSON de tokens e serviços passaram `Draft202012Validator`; `npm run build` e os três `assemble*Debug` passaram. A inspeção do APK Modern confirmou `assets/services.json` com os quatro serviços Android.
- A publicação usa a imagem `iku-portal:0.1.13` após a compilação Next.js local; `Dockerfile.prebuilt` só empacota os artefactos standalone, sem recompilar a aplicação no nó VPS.
- Publicação VPS em 2026-11-30: portal `iku-portal:0.1.13` em K3s, rollout 1/1 Ready. `https://app.iknowu.org/login` respondeu 200; `/api/auth/google-config` respondeu 200 com `configured=true`; `/api/homelab/status` respondeu 401 sem sessão (proteção esperada); `/services` redirecionou para `/login` (rota autenticada). Build standalone e construção de imagem remota concluídos; o construtor Docker no VPS ficou limitado a 1 GiB. O APK não foi instalado nem validado no Redmi nesta sessão.
