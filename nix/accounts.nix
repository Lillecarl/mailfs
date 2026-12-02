# Account options and their config.toml form, shared by the home-manager
# module and the NixOS service.
{ lib }:

let
  endpoint =
    {
      port,
      tls,
      what,
    }:
    {
      host = lib.mkOption {
        type = lib.types.str;
        description = "${what} server host name.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = port;
        description = "${what} server port.";
      };
      tls = lib.mkOption {
        type = lib.types.enum [
          "tls"
          "starttls"
          "plain"
        ];
        default = tls;
        description = "How the ${what} connection is encrypted.";
      };
    };

  # Every path option is a string, never a Nix path: a path would copy the
  # secret into the world-readable store.
  secretOption =
    description: example:
    lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      inherit description example;
    };

  passwordOptions = [
    "passwordFile"
    "passwordCommand"
    "passwordCredentialFile"
    "passwordCredentialEncryptedFile"
    "passwordSecretService"
  ];
in
{
  module =
    { name, ... }:
    {
      options = {
        user = lib.mkOption {
          type = lib.types.str;
          example = "me@example.org";
          description = "Login name for IMAP and SMTP.";
        };
        from = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          example = "Me <me@example.org>";
          description = "From for mail written without one. Defaults to `user`.";
        };
        imap = endpoint {
          port = 993;
          tls = "tls";
          what = "IMAP";
        };
        smtp = endpoint {
          port = 587;
          tls = "starttls";
          what = "SMTP submission";
        };

        passwordFile = secretOption "Path of a file whose first line is the password, read by mailfs itself." (
          lib.literalExpression ''config.sops.secrets."mail/${name}".path''
        );
        passwordCommand = secretOption "Shell command whose first output line is the password." "pass show mail/${name}";
        passwordCredentialFile = secretOption ''
          Path of a file whose first line is the password, handed to mailfs as a
          systemd credential (LoadCredential=). systemd reads it as root and
          gives mailfs a private copy, so under the NixOS service the file can
          stay readable by root alone.
        '' "/run/secrets/mail-${name}";
        passwordCredentialEncryptedFile = secretOption ''
          Path of a `systemd-creds encrypt` blob (LoadCredentialEncrypted=),
          sealed to this host or its TPM. Safe to keep anywhere, the Nix store
          excepted.
        '' "/etc/credstore.encrypted/mail-${name}";
        passwordSecretService = lib.mkOption {
          type = lib.types.nullOr (lib.types.attrsOf lib.types.str);
          default = null;
          example = {
            service = "mailfs";
            account = name;
          };
          description = ''
            Attributes of a Secret Service item (KeePassXC, GNOME Keyring),
            read over the session bus. home-manager only: a system service has
            no session bus.
          '';
        };
      };
    };

  /**
    The config.toml table of one account.
  */
  toToml =
    name: a:
    lib.filterAttrs (_: v: v != null) {
      inherit (a) user from;
      imap_host = a.imap.host;
      imap_port = a.imap.port;
      imap_tls = a.imap.tls;
      smtp_host = a.smtp.host;
      smtp_port = a.smtp.port;
      smtp_tls = a.smtp.tls;
      password_file = a.passwordFile;
      password_command = a.passwordCommand;
      password_secret_service = a.passwordSecretService;
      password_credential =
        if a.passwordCredentialFile != null || a.passwordCredentialEncryptedFile != null then
          name
        else
          null;
    };

  /**
    systemd service settings that load each account's credential, by account name.
  */
  credentials = accounts: {
    LoadCredential = lib.mapAttrsToList (n: a: "${n}:${a.passwordCredentialFile}") (
      lib.filterAttrs (_: a: a.passwordCredentialFile != null) accounts
    );
    LoadCredentialEncrypted = lib.mapAttrsToList (n: a: "${n}:${a.passwordCredentialEncryptedFile}") (
      lib.filterAttrs (_: a: a.passwordCredentialEncryptedFile != null) accounts
    );
  };

  /**
    One assertion per account: exactly one password backend.
  */
  assertions =
    prefix: accounts:
    lib.mapAttrsToList (name: a: {
      assertion = lib.length (lib.filter (o: a.${o} != null) passwordOptions) == 1;
      message = "${prefix}.accounts.${name}: set exactly one of ${lib.concatStringsSep ", " passwordOptions}.";
    }) accounts;
}
