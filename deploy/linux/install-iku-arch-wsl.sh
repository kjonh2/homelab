#!/usr/bin/env bash
set -Eeuo pipefail

# Installs the Arch Linux system requested for the external Samsung SSD.
# Run as root inside WSL Ubuntu while the matching USB disk is attached.
readonly EXPECTED_SERIAL='S4CZNF0N208699X'
readonly EXPECTED_MIN=950000000000
readonly EXPECTED_MAX=1050000000000
readonly BOOTSTRAP='/opt/iku-arch-bootstrap/root.x86_64'
readonly SHIM_ROOT='/opt/iku-arch-bootstrap/shim-package/extracted/usr/lib/shim'
readonly TARGET_MOUNT='/mnt/iku-arch-target'
readonly ADMIN_USER='kiko'
readonly ADMIN_KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDxaLldy6eick3voFLFQnBa+LUr7i8bqZ6zQ0R2tpapl kiko@iknowu.org'
target_mounted=0
target_boot_mounted=0

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
cleanup() {
  set +e
  if [[ -x "$BOOTSTRAP/usr/bin/gpgconf" && -d "$BOOTSTRAP/mnt/etc/pacman.d/gnupg" ]]; then
    chroot "$BOOTSTRAP" /usr/bin/gpgconf --homedir /mnt/etc/pacman.d/gnupg --kill all >/dev/null 2>&1
  fi
  while read -r pid; do
    [[ -n "$pid" ]] || continue
    args="$(ps -p "$pid" -o args= 2>/dev/null)"
    [[ "$args" == *"--homedir /mnt//etc/pacman.d/gnupg"* ]] && kill "$pid" 2>/dev/null
  done < <(pgrep -x gpg-agent 2>/dev/null || true)
  for p in "$BOOTSTRAP/mnt" "$BOOTSTRAP/run" "$BOOTSTRAP/dev/pts" "$BOOTSTRAP/dev" "$BOOTSTRAP/sys" "$BOOTSTRAP/proc"; do
    mountpoint -q "$p" && umount -R "$p"
  done
  if (( target_boot_mounted )); then umount "$TARGET_MOUNT/boot"; fi
  if (( target_mounted )); then umount "$TARGET_MOUNT"; fi
  cryptsetup status iku-crypt >/dev/null 2>&1 && cryptsetup close iku-crypt
}
trap cleanup EXIT

[[ $EUID -eq 0 ]] || fail 'Run this installer as root in WSL.'
[[ -x "$BOOTSTRAP/usr/bin/pacstrap" ]] || fail 'Arch bootstrap is not prepared.'
[[ -s "$SHIM_ROOT/shimx64.efi.signed.latest" && -s "$SHIM_ROOT/mmx64.efi" ]] || fail 'Ubuntu Microsoft-signed shim and MokManager are not staged.'

# Fail before touching the disk if the WSL host lacks any required utilities.
# This prevents an interrupted install caused by a missing host helper after
# the GPT or filesystems have already changed.
for command_name in lsblk awk blockdev sgdisk grep udevadm mkfs.fat cryptsetup mount umount mountpoint chroot arch-chroot genfstab sed install openssl sbsign sbverify strings chmod cp pgrep ps sync yes; do
  command -v "$command_name" >/dev/null 2>&1 || fail "Required host command is missing: $command_name"
done
shim_sbat_generation="$(strings -a "$SHIM_ROOT/shimx64.efi.signed.latest" | awk -F, '$1 == "shim" && $3 == "UEFI shim" && $2 ~ /^[0-9]+$/ {print $2; exit}')"
[[ "$shim_sbat_generation" =~ ^[0-9]+$ ]] && (( shim_sbat_generation >= 4 )) \
  || fail "Staged Microsoft shim is missing SBAT generation 4 or newer (found: ${shim_sbat_generation:-unknown})."
shim_signature_info="$(sbverify --list "$SHIM_ROOT/shimx64.efi.signed.latest" 2>&1)" \
  || fail 'Staged shim does not contain a readable Secure Boot signature.'
grep -Fq 'Microsoft Corporation UEFI CA 2011' <<<"$shim_signature_info" \
  || fail 'Staged shim is not signed by the expected Microsoft UEFI CA 2011.'
if mountpoint -q "$TARGET_MOUNT" || mountpoint -q "$TARGET_MOUNT/boot"; then
  fail "Target mount path is already mounted; refusing to unmount or overwrite it: $TARGET_MOUNT"
fi

mapfile -t matches < <(lsblk -dnpo NAME,SERIAL,TRAN | awk -v s="$EXPECTED_SERIAL" '$2 == s && $3 == "usb" {print $1}')
[[ ${#matches[@]} -eq 1 ]] || fail "Expected exactly one USB disk with serial $EXPECTED_SERIAL; found ${#matches[@]}"
readonly disk="${matches[0]}"
readonly bytes="$(blockdev --getsize64 "$disk")"
(( bytes >= EXPECTED_MIN && bytes <= EXPECTED_MAX )) || fail "Target size is unexpected: $bytes"
lsblk -dno MODEL,SERIAL,SIZE,TRAN "$disk"
printf '\nTarget confirmed by serial %s; the 4 TB Seagate and Windows NVMe are excluded.\n' "$EXPECTED_SERIAL"

partnum() { lsblk -nrpo NAME,PARTN "$disk" | awk -v n="$1" '$2 == n {print $1}'; }

# The user explicitly confirmed erasing this exact disk. Keep an identity guard
# immediately before destructive stages. Reuse the matching GPT when resuming
# after an interrupted run instead of needlessly zapping it again.
[[ "$(lsblk -dnro SERIAL "$disk" | xargs)" == "$EXPECTED_SERIAL" ]] || fail 'Target serial changed; refusing to write.'
current_parts="$(lsblk -nrpo PARTN,PARTLABEL,PARTTYPE "$disk")"
if grep -Fqx '1 IKU_EFI c12a7328-f81f-11d2-ba4b-00a0c93ec93b' <<<"$current_parts" \
  && grep -Fqx '2 IKU_LUKS ca7d7ccb-63ed-4c53-861c-1742536059cc' <<<"$current_parts"; then
  printf 'Existing GPT already matches the IKU EFI/LUKS layout; keeping it.\n'
else
  sgdisk --zap-all "$disk"
  sgdisk --clear \
    --new=1:1MiB:+2048MiB --typecode=1:EF00 --change-name=1:IKU_EFI \
    --new=2:0:0 --typecode=2:8309 --change-name=2:IKU_LUKS \
    "$disk"
fi
# The WSL USB disk driver updates the kernel partition table as sgdisk writes
# it; partprobe is not installed in this minimal Ubuntu distribution.
udevadm settle
efi_part="$(partnum 1)"
luks_part="$(partnum 2)"
[[ -b "$efi_part" && -b "$luks_part" ]] || fail 'New EFI/LUKS partitions were not detected.'

# This is a reinstall of the previously authorized target. Reformat the EFI
# partition even when the GPT layout already matches, removing stale unsigned
# loaders before laying down the shim/MOK chain.
mkfs.fat -F32 -n IKU_EFI "$efi_part"

if cryptsetup status iku-crypt >/dev/null 2>&1; then
  fail 'The IKU LUKS mapping is already open; close it before resuming.'
fi
if cryptsetup isLuks "$luks_part" >/dev/null 2>&1; then
  printf '\nExisting LUKS2 volume found. Enter its passphrase to resume; input stays hidden.\n'
  IFS= read -r -s -p 'Existing disk passphrase: ' luks_pass; printf '\n'
  [[ -n "$luks_pass" ]] || fail 'Passphrase cannot be empty.'
else
  printf '\nSet a strong LUKS passphrase. Input is hidden and stays in this terminal.\n'
  IFS= read -r -s -p 'New disk passphrase: ' luks_pass; printf '\n'
  IFS= read -r -s -p 'Repeat disk passphrase: ' luks_pass2; printf '\n'
  [[ -n "$luks_pass" && "$luks_pass" == "$luks_pass2" ]] || fail 'Passphrases did not match.'
  unset luks_pass2
  printf '%s' "$luks_pass" | cryptsetup luksFormat --batch-mode --type luks2 --cipher aes-xts-plain64 --key-size 512 --pbkdf argon2id --label IKU_LUKS --key-file - "$luks_part"
fi
printf '%s' "$luks_pass" | cryptsetup open --key-file - "$luks_part" iku-crypt
unset luks_pass
# Keep the existing LUKS passphrase, but format its root filesystem for a clean
# reinstall. The disk serial check above is the guard for this destructive step.
mkfs.ext4 -F -L IKU_ROOT /dev/mapper/iku-crypt

mkdir -p "$TARGET_MOUNT"
mount -o noatime /dev/mapper/iku-crypt "$TARGET_MOUNT"
target_mounted=1
mkdir -p "$TARGET_MOUNT/boot"
mount "$efi_part" "$TARGET_MOUNT/boot"
target_boot_mounted=1

# Use the checksum-verified Arch bootstrap's own pacman/pacstrap and current
# official fastly mirror. This avoids mixing Ubuntu's package manager with Arch.
sed -i 's|^#Server = https://fastly\.mirror\.pkgbuild\.com/\$repo/os/\$arch|Server = https://fastly.mirror.pkgbuild.com/$repo/os/$arch|' "$BOOTSTRAP/etc/pacman.d/mirrorlist"
mkdir -p "$BOOTSTRAP/mnt" "$BOOTSTRAP/run" "$BOOTSTRAP/dev/pts" "$BOOTSTRAP/sys" "$BOOTSTRAP/proc"
mount --rbind "$TARGET_MOUNT" "$BOOTSTRAP/mnt"
mount --make-rslave "$BOOTSTRAP/mnt"
mount --rbind /dev "$BOOTSTRAP/dev"
mount --make-rslave "$BOOTSTRAP/dev"
mount -t proc proc "$BOOTSTRAP/proc"
mount --rbind /sys "$BOOTSTRAP/sys"
mount --make-rslave "$BOOTSTRAP/sys"
mount --bind /run "$BOOTSTRAP/run"

packages=(
  base base-devel linux-lts linux-firmware amd-ucode
  e2fsprogs cryptsetup dosfstools systemd sudo openssl sbsigntools mokutil
  networkmanager openssh tailscale nftables
  xorg-server xfce4 xfce4-goodies lightdm lightdm-gtk-greeter
  firefox chromium mesa vulkan-radeon vulkan-tools libva-mesa-driver
  pipewire pipewire-alsa pipewire-pulse wireplumber alsa-utils
  bluez bluez-utils git curl wget python python-pip nodejs npm
  tmux jq ripgrep neovim docker docker-compose
  llama-cpp ggml-vulkan ollama python-playwright
)
printf '\nInstalling Arch base system and requested local inference/browser stack.\n'
chroot "$BOOTSTRAP" /usr/bin/pacman-key --init
chroot "$BOOTSTRAP" /usr/bin/pacman-key --populate archlinux
# Initialize a clean target keyring as documented by pacstrap. The previous
# attempt copied an incomplete keyring and failed package signature validation.
{ yes '' || true; } | chroot "$BOOTSTRAP" /usr/bin/pacstrap -K /mnt "${packages[@]}"

genfstab -U "$TARGET_MOUNT" > "$TARGET_MOUNT/etc/fstab"
crypt_uuid="$(cryptsetup luksUUID "$luks_part")"
root_uuid="$(blkid -s UUID -o value /dev/mapper/iku-crypt)"

install -d -m 0755 "$TARGET_MOUNT/boot/EFI/Linux" "$TARGET_MOUNT/boot/EFI/BOOT" \
  "$TARGET_MOUNT/boot/loader" "$TARGET_MOUNT/etc/sudoers.d" "$TARGET_MOUNT/etc/secureboot" \
  "$TARGET_MOUNT/etc/initcpio/post" "$TARGET_MOUNT/etc/pacman.d/hooks" \
  "$TARGET_MOUNT/usr/local/sbin" "$TARGET_MOUNT/etc/kernel"
printf 'rd.luks.name=%s=iku-crypt root=UUID=%s rw rootwait\n' "$crypt_uuid" "$root_uuid" \
  > "$TARGET_MOUNT/etc/kernel/cmdline"

# A signed shim from Ubuntu is the firmware-trusted first stage. Its MOK
# manager lets the user enroll our public certificate without replacing the
# firmware's existing Microsoft/OEM keys or disabling Secure Boot.
cp "$SHIM_ROOT/shimx64.efi.signed.latest" "$TARGET_MOUNT/boot/EFI/BOOT/BOOTX64.EFI"
cp "$SHIM_ROOT/mmx64.efi" "$TARGET_MOUNT/boot/EFI/BOOT/mmx64.efi"
arch-chroot "$TARGET_MOUNT" openssl req -new -x509 -newkey rsa:2048 -sha256 -nodes \
  -keyout /etc/secureboot/iku-mok.key -out /etc/secureboot/iku-mok.crt \
  -addext 'basicConstraints=critical,CA:FALSE' \
  -addext 'keyUsage=critical,digitalSignature' \
  -addext 'extendedKeyUsage=codeSigning' \
  -days 3650 -subj '/CN=IKU Arch Secure Boot/'
arch-chroot "$TARGET_MOUNT" chmod 0600 /etc/secureboot/iku-mok.key
arch-chroot "$TARGET_MOUNT" openssl x509 -in /etc/secureboot/iku-mok.crt -outform DER \
  -out /boot/EFI/BOOT/IKU_MOK.cer

cat > "$TARGET_MOUNT/etc/initcpio/post/iku-sign-uki" <<'HOOK'
#!/usr/bin/env bash
set -Eeuo pipefail
uki="${3:-}"
[[ -n "$uki" && -s "$uki" ]] || exit 0
tmp="${uki}.signed"
trap 'rm -f "$tmp"' EXIT
sbsign --key /etc/secureboot/iku-mok.key --cert /etc/secureboot/iku-mok.crt \
  --output "$tmp" "$uki"
sbverify --cert /etc/secureboot/iku-mok.crt "$tmp" >/dev/null
install -m 0644 "$tmp" /boot/EFI/Linux/arch-iku.efi
rm -f "$uki"
HOOK
chmod 0755 "$TARGET_MOUNT/etc/initcpio/post/iku-sign-uki"

cat > "$TARGET_MOUNT/usr/local/sbin/iku-sign-bootloader" <<'SIGN'
#!/usr/bin/env bash
set -Eeuo pipefail
src=/usr/lib/systemd/boot/efi/systemd-bootx64.efi
tmp=/boot/EFI/BOOT/.grubx64.efi.signed
[[ -s "$src" ]]
sbsign --key /etc/secureboot/iku-mok.key --cert /etc/secureboot/iku-mok.crt \
  --output "$tmp" "$src"
sbverify --cert /etc/secureboot/iku-mok.crt "$tmp" >/dev/null
install -m 0644 "$tmp" /boot/EFI/BOOT/grubx64.efi
rm -f "$tmp"
SIGN
chmod 0755 "$TARGET_MOUNT/usr/local/sbin/iku-sign-bootloader"

cat > "$TARGET_MOUNT/etc/pacman.d/hooks/95-iku-sign-bootloader.hook" <<'HOOK'
[Trigger]
Operation = Install
Operation = Upgrade
Type = Package
Target = systemd

[Action]
Description = Signing IKU systemd-boot for Secure Boot via shim/MOK
When = PostTransaction
Exec = /usr/local/sbin/iku-sign-bootloader
HOOK

# mkinitcpio creates a single signed UKI with the LUKS command line and CPU
# microcode inside it. systemd-boot discovers it under EFI/Linux automatically.
cat > "$TARGET_MOUNT/etc/mkinitcpio.d/linux-lts.preset" <<'PRESET'
ALL_config='/etc/mkinitcpio.conf'
ALL_kver='/boot/vmlinuz-linux-lts'
PRESETS=('default')
default_uki='/boot/EFI/Linux/.arch-iku-unsigned.efi'
default_cmdline='/etc/kernel/cmdline'
PRESET
cat > "$TARGET_MOUNT/boot/loader/loader.conf" <<'EOF'
timeout 3
editor no
EOF

printf 'en_US.UTF-8 UTF-8\npt_PT.UTF-8 UTF-8\n' > "$TARGET_MOUNT/etc/locale.gen"
echo 'LANG=pt_PT.UTF-8' > "$TARGET_MOUNT/etc/locale.conf"
echo 'KEYMAP=pt-latin1' > "$TARGET_MOUNT/etc/vconsole.conf"
echo 'iku-core' > "$TARGET_MOUNT/etc/hostname"
cat > "$TARGET_MOUNT/etc/hosts" <<'EOF'
127.0.0.1 localhost
::1       localhost
127.0.1.1 iku-core.localdomain iku-core
EOF
ln -sf /usr/share/zoneinfo/Europe/Paris "$TARGET_MOUNT/etc/localtime"

arch-chroot "$TARGET_MOUNT" locale-gen
arch-chroot "$TARGET_MOUNT" useradd --create-home --groups wheel,audio,video,storage --shell /bin/bash kiko
arch-chroot "$TARGET_MOUNT" useradd --create-home --system --home-dir /home/iku --groups audio,video --shell /usr/bin/nologin iku
arch-chroot "$TARGET_MOUNT" passwd --lock root
arch-chroot "$TARGET_MOUNT" passwd --lock iku
install -d -m 0700 -o 1000 -g 1000 "$TARGET_MOUNT/home/kiko/.ssh"
printf '%s\n' "$ADMIN_KEY" > "$TARGET_MOUNT/home/kiko/.ssh/authorized_keys"
chown 1000:1000 "$TARGET_MOUNT/home/kiko/.ssh/authorized_keys"
chmod 0600 "$TARGET_MOUNT/home/kiko/.ssh/authorized_keys"
printf '%%wheel ALL=(ALL:ALL) ALL\n' > "$TARGET_MOUNT/etc/sudoers.d/10-wheel"
chmod 0440 "$TARGET_MOUNT/etc/sudoers.d/10-wheel"
sed -i '/^HOOKS=/c\HOOKS=(base systemd microcode autodetect modconf kms keyboard sd-vconsole block sd-encrypt filesystems fsck)' "$TARGET_MOUNT/etc/mkinitcpio.conf"
sed -i 's/^#PasswordAuthentication yes/PasswordAuthentication no/; s/^#PermitRootLogin prohibit-password/PermitRootLogin no/' "$TARGET_MOUNT/etc/ssh/sshd_config"
printf 'AllowUsers kiko\nAuthenticationMethods publickey\n' >> "$TARGET_MOUNT/etc/ssh/sshd_config"
cat > "$TARGET_MOUNT/etc/nftables.conf" <<'NFT'
flush ruleset
table inet filter {
  chain input {
    type filter hook input priority filter; policy drop;
    iif lo accept
    ct state established,related accept
    iifname "tailscale0" accept
    udp dport 41641 accept
    ip protocol icmp accept
    ip6 nexthdr ipv6-icmp accept
  }
  chain forward { type filter hook forward priority filter; policy drop; }
  chain output { type filter hook output priority filter; policy accept; }
}
NFT
cat > "$TARGET_MOUNT/etc/systemd/system/iku-unsloth-setup.service" <<'UNIT'
[Unit]
Description=Install Unsloth Studio in CPU and GGUF mode
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=iku
Environment=HOME=/home/iku
Environment=UNSLOTH_NO_TORCH=1
WorkingDirectory=/home/iku
ExecStart=/usr/bin/bash -lc 'if [[ ! -x ~/.local/bin/unsloth ]]; then curl -fsSL https://unsloth.ai/install.sh | UNSLOTH_NO_TORCH=1 sh; fi'
RemainAfterExit=yes
UNIT
cat > "$TARGET_MOUNT/etc/systemd/system/iku-unsloth.service" <<'UNIT'
[Unit]
Description=Unsloth Studio local web interface
Requires=iku-unsloth-setup.service
After=iku-unsloth-setup.service

[Service]
Type=simple
User=iku
Environment=HOME=/home/iku
WorkingDirectory=/home/iku
ExecStart=/usr/bin/bash -lc 'exec unsloth studio -H 127.0.0.1 -p 8888'
Restart=on-failure
RestartSec=15
UNIT
cat > "$TARGET_MOUNT/etc/systemd/system/iku-browser.service" <<'UNIT'
[Unit]
Description=IKU headless Chromium for local browser automation
After=network.target

[Service]
Type=simple
User=iku
Environment=HOME=/home/iku
ExecStart=/usr/bin/chromium --headless --no-first-run --disable-dev-shm-usage --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --user-data-dir=/home/iku/.config/iku-chromium about:blank
Restart=on-failure
RestartSec=5
UNIT
arch-chroot "$TARGET_MOUNT" mkinitcpio -P
arch-chroot "$TARGET_MOUNT" systemctl enable NetworkManager systemd-resolved tailscaled nftables sshd docker.service ollama.service lightdm iku-unsloth.service iku-browser.service
arch-chroot "$TARGET_MOUNT" bootctl --esp-path=/boot --no-variables install
arch-chroot "$TARGET_MOUNT" /usr/local/sbin/iku-sign-bootloader
# bootctl install writes its own fallback binary, so restore the Microsoft-
# signed shim as the firmware entry point only after bootctl finishes.
cp "$SHIM_ROOT/shimx64.efi.signed.latest" "$TARGET_MOUNT/boot/EFI/BOOT/BOOTX64.EFI"
cp "$SHIM_ROOT/mmx64.efi" "$TARGET_MOUNT/boot/EFI/BOOT/mmx64.efi"
arch-chroot "$TARGET_MOUNT" sbverify --cert /etc/secureboot/iku-mok.crt /boot/EFI/BOOT/grubx64.efi
arch-chroot "$TARGET_MOUNT" sbverify --cert /etc/secureboot/iku-mok.crt /boot/EFI/Linux/arch-iku.efi
arch-chroot "$TARGET_MOUNT" visudo -c

printf '\nSet a separate local admin password for %s (input is hidden).\n' "$ADMIN_USER"
IFS= read -r -s -p 'Local admin password: ' admin_pass; printf '\n'
IFS= read -r -s -p 'Repeat admin password: ' admin_pass2; printf '\n'
[[ -n "$admin_pass" && "$admin_pass" == "$admin_pass2" ]] || fail 'Admin passwords did not match.'
unset admin_pass2
printf '%s:%s\n' "$ADMIN_USER" "$admin_pass" | chroot "$BOOTSTRAP" /usr/bin/arch-chroot /mnt chpasswd
unset admin_pass

sync
printf '\nArch installation is complete on the verified USB SSD.\n'
printf 'Target serial: %s\nLUKS UUID: %s\nEFI partition: %s\n' "$EXPECTED_SERIAL" "$crypt_uuid" "$efi_part"
printf 'Secure Boot chain: Microsoft-signed shim -> MOK-signed systemd-boot -> MOK-signed UKI.\n'
printf 'First boot: keep Secure Boot enabled. If firmware rejects the USB shim, use Acer Security > Select an UEFI file as trusted for executing and trust EFI/BOOT/BOOTX64.EFI; then boot it. In MokManager, enroll EFI/BOOT/IKU_MOK.cer.\n'
printf 'No boot files were written to the Windows NVMe or the 4 TB Seagate.\n'
