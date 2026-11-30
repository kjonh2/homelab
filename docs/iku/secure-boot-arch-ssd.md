# Secure Boot no SSD Arch do Iku

## Estado confirmado

- Alvo pretendido: Samsung 860 QVO USB de 1 TB, serial `S4CZNF0N208699X`.
- O utilizador quer manter Secure Boot ativo.
- O instalador prepara a cadeia Microsoft-signed shim → systemd-boot assinado pela MOK → UKI assinado pela MOK. A chave pública fica em `EFI/BOOT/IKU_MOK.cer` na partição EFI.
- A cadeia ainda não foi confirmada por um arranque físico. No último inventário do Windows, o Samsung não estava enumerado; apenas o NVMe interno e o Seagate de 4 TB apareciam. Não escrever em nenhum disco até voltar a validar o serial.
- O instalador guardado em [`deploy/linux/install-iku-arch-wsl.sh`](../../deploy/linux/install-iku-arch-wsl.sh) é protegido pelo serial USB e intervalo de capacidade do Samsung; a sintaxe foi validada com `bash -n`. Não o executar enquanto o alvo não estiver enumerado.

## Primeiro arranque no Acer Aspire AG15-42P

O guia de ciclo de vida da Acer para o AG15-42P documenta BIOS UEFI, Secure Boot e a opção **Security → Select an UEFI file as trusted for executing**. Essa opção seleciona um ficheiro `.efi` numa partição FAT32, acrescenta o hash à base `db` de confiança e cria uma entrada de arranque. O manual avisa que os valores reais podem variar conforme BIOS/modelo. [Guia oficial Acer AG15-42P](https://global-download.acer.com/GDFiles/Document/Lifecycle%20Ext.%20Guide/Lifecycle%20Ext.%20Guide_Acer_1.0_A_A.pdf?BC=ACER&LC=en&OS=ALL&SC=PA_6&Step1=&Step2=&Step3=ASPIRE+AG15-42P&acerid=638669190798879389)

1. Mantém **Boot Mode = UEFI** e **Secure Boot = Enabled**. Não escolhas “Erase all Secure Boot Setting” nem “Restore Secure Boot to Factory Default”.
2. Se o firmware bloquear a execução do USB antes de mostrar o MokManager, entra no BIOS com F2 e abre **Security → Select an UEFI file as trusted for executing**. Escolhe o volume USB do Samsung e o ficheiro `EFI/BOOT/BOOTX64.EFI` (shim). Dá-lhe uma descrição como `IKU Arch shim` e confirma. Isto confia no hash desse ficheiro mantendo Secure Boot ativo; se o shim for substituído numa reinstalação futura, o hash terá de ser confiado outra vez.
3. Guarda com F10 e escolhe a nova entrada `IKU Arch shim` ou o USB no menu F12.
4. Quando o MokManager abrir, escolhe **Enroll key from disk**, seleciona `IKU_EFI` → `EFI/BOOT/IKU_MOK.cer`, confirma a inscrição e reinicia. Mantém Secure Boot ativo.
5. Se o MokManager não abrir e aparecer outra mensagem, fotografa o texto exato antes de alterar mais opções; não desligues Secure Boot nem apagues as chaves existentes.

O shim usa o MokManager para inscrever uma MOK quando a chave ainda não está na lista MOK. Para mídia removível, o shim procura o segundo estágio `grubx64.efi` no mesmo diretório do `BOOTX64.EFI`; aqui esse nome aponta ao systemd-boot assinado pela MOK. O hook post do mkinitcpio recebe kernel, initramfs e, no terceiro argumento, o UKI gerado, que o instalador assina e coloca em `EFI/Linux`. [Formato de mídia removível do shim](https://github.com/rhboot/shim/blob/main/README.fallback) · [Argumentos dos post hooks do mkinitcpio](https://wiki.archlinux.org/title/Mkinitcpio#Post_hooks) · [ArchWiki: shim/MOK](https://wiki.archlinux.org/title/Sbctl#Using_a_signed_boot_loader)

## Verificação após iniciar o Arch

Depois de arrancar no Arch, verifica o estado antes de declarar a instalação pronta:

```bash
sudo mokutil --sb-state
sudo mokutil --list-enrolled | grep -F 'IKU Arch Secure Boot'
sudo bootctl status
sudo sbverify --list /boot/EFI/Linux/arch-iku.efi
```

O resultado esperado é Secure Boot ativo, a MOK `IKU Arch Secure Boot` inscrita, systemd-boot iniciado através do shim, e o UKI com assinatura válida. Só depois se considera concluída a instalação Secure Boot.

## Revalidação do hardware — 2026-11-30

O Windows arrancou em UEFI (`BiosFirmwareType: Uefi`). `Get-Disk` enumerou apenas o Kingston NVMe interno e o Seagate USB de 4 TB; o Samsung `S4CZNF0N208699X` de 1 TB não estava ligado. O registo de estado do Windows contém `UEFISecureBootEnabled=1`, embora `Confirm-SecureBootUEFI` tenha sido negado por falta do privilégio necessário. A cópia staged do shim identifica uma assinatura Microsoft UEFI CA 2011 e o `mmx64.efi` está presente; o instalador passa `bash -n`. Nenhuma partição, chave UEFI ou opção do firmware foi alterada nesta revalidação. A cadeia shim/MOK/UKI continua por verificar até arrancar fisicamente o Samsung e confirmar os comandos acima.

## Pré-verificação do instalador — 2026-11-30

Antes de modificar partições, o instalador agora exige `strings`, extrai o SBAT do shim e recusa gerações inferiores a 4. Também exige uma assinatura legível cujo emissor inclua `Microsoft Corporation UEFI CA 2011`. A leitura local do pacote staged `shim-signed_1.58+15.8-0ubuntu1_amd64.deb` confirmou `shim,4` e essa cadeia de certificados; `sbverify` mostrou um aviso sobre intervalos PE/COFF, mas encontrou a assinatura. Esta é uma pré-verificação do artefacto staged, não prova que o firmware do portátil aceite o shim.

A MOK gerada pelo instalador inclui agora `basicConstraints=CA:FALSE`, `keyUsage=digitalSignature` e `extendedKeyUsage=codeSigning`. A sintaxe Bash foi verificada. A atualização não instalou nem arrancou o SSD: o Samsung não está ligado e o instalador só deve ser executado depois de confirmar novamente o serial exato.

## Preparação local antes de voltar a ligar o SSD — 2026-11-30 10:02 Europe/Paris

A auditoria read-only confirmou que o bootstrap Arch e os binários Ubuntu `shim-signed`/MokManager estão staged no WSL, e que os comandos de particionamento, LUKS, `arch-chroot` e assinatura requeridos pelo instalador existem. A sintaxe Bash do script foi validada. O script agora verifica ferramentas e o estado dos pontos de montagem antes de alterar o GPT; usa `/mnt/iku-arch-target` e só desmonta esse root/EFI se os tiver montado nesta execução. Windows e WSL continuam sem enumerar o Samsung USB pelo serial `S4CZNF0N208699X`, portanto a instalação e o arranque Secure Boot ainda não foram executados/verificados.

O desbloqueio LUKS continua a pedir uma frase secreta digitada no teclado. A instalação não implementa autenticação ou desbloqueio por QR no Android. A MOK privada fica dentro do root encriptado; o certificado público para inscrição fica na EFI. Não declarar o objetivo Android/QR concluído.

## Verificação posterior — 2026-11-30 13:31 Europe/Paris

Uma nova consulta `Get-Disk` encontrou apenas o Kingston NVMe interno (953.9 GiB) e o Seagate USB de 4 TB (3,726 GiB); o Samsung 860 QVO de 1 TB e serial `S4CZNF0N208699X` continua ausente. `Confirm-SecureBootUEFI` foi negado com `UnauthorizedAccessException`, por isso o estado do firmware não foi confirmado nesta sessão. Nenhum disco, partição ou configuração de firmware foi alterado.
## Verificação do Acer e artefacto shim — 2026-11-30 19:35 Europe/Paris

Windows identifica o portátil como Acer Aspire AG15-42P, BIOS V1.11 datado de 2026-04-22, e o registo `UEFISecureBootEnabled` está a `1`. A página oficial Acer lista BIOS V1.11 como a versão mais recente publicada em 2026-05-12. No WSL, o pacote staged é `shim-signed_1.58+15.8-0ubuntu1`; o shim passa a pré-verificação do instalador (SBAT `shim,4`, assinatura legível Microsoft UEFI CA 2011) e o MokManager está presente.

Ainda não inspecionei a base UEFI `db` do firmware para confirmar se contém Microsoft UEFI CA 2011 e/ou CA 2023. A Acer documenta que a validação dessas bases requer PowerShell como Administrador; a sua página do modelo lista V1.11, mas isso, por si só, não prova quais certificados estão inscritos. A orientação Microsoft diz que o shim 2011 continua a arrancar apenas quando a CA 2011 ainda está na base `db` e nem a assinatura nem o nível SBAT foram revogados. Portanto, não declaro compatibilidade Secure Boot confirmada. O SSD Samsung de 1 TB não está ligado; não houve escrita em qualquer disco nem alteração ao firmware.
