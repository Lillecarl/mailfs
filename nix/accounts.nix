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

  # Two secrets per account use the same backends: the password, and the key
  # of the encrypted cache. `credential` is the systemd credential name.
  uses = {
    password = {
      toml = "password";
      what = "the password";
      credential = name: name;
      required = true;
    };
    cacheKey = {
      toml = "cache_key";
      what = "the cache key";
      credential = name: "${name}-cache-key";
      required = false;
    };
  };

  backends = [
    "File"
    "Command"
    "CredentialFile"
    "CredentialEncryptedFile"
    "SecretService"
  ];

  # Every path option is a string, never a Nix path: a path would copy the
  # secret into the world-readable store.
  pathOption =
    description: example:
    lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      inherit description example;
    };

  secretOptions = prefix: use: name: {
    "${prefix}File" =
      pathOption "Path of a file whose first line is ${use.what}, read by mailfs itself." (
        lib.literalExpression ''config.sops.secrets."mail/${name}".path''
      );
    "${prefix}Command" =
      pathOption "Shell command whose first output line is ${use.what}." "pass show mail/${name}";
    "${prefix}CredentialFile" = pathOption ''
      Path of a file whose first line is ${use.what}, handed to mailfs as a
      systemd credential (LoadCredential=). systemd reads it as root and
      gives mailfs a private copy, so under the NixOS service the file can
      stay readable by root alone.
    '' "/run/secrets/mail-${name}";
    "${prefix}CredentialEncryptedFile" = pathOption ''
      Path of a `systemd-creds encrypt` blob holding ${use.what}
      (LoadCredentialEncrypted=), sealed to this host or its TPM. Safe to keep
      anywhere, the Nix store excepted.
    '' "/etc/credstore.encrypted/mail-${name}";
    "${prefix}SecretService" = lib.mkOption {
      type = lib.types.nullOr (lib.types.attrsOf lib.types.str);
      default = null;
      example = {
        service = "mailfs";
        account = name;
      };
      description = ''
        Attributes of a Secret Service item (KeePassXC, GNOME Keyring) holding
        ${use.what}, read over the session bus. home-manager only: a system
        service has no session bus.
      '';
    };
  };

  secretToml =
    prefix: use: name: a:
    let
      credential = a."${prefix}CredentialFile" != null || a."${prefix}CredentialEncryptedFile" != null;
    in
    {
      "${use.toml}_file" = a."${prefix}File";
      "${use.toml}_command" = a."${prefix}Command";
      "${use.toml}_secret_service" = a."${prefix}SecretService";
      "${use.toml}_credential" = if credential then use.credential name else null;
    };

  setBackends = prefix: a: lib.filter (b: a."${prefix}${b}" != null) backends;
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
        sieve = {
          enable = lib.mkEnableOption ''
            the account's Sieve filter scripts under `.sieve/` in the mount,
            editable, checked by the server on every save, and dry-run against
            stored mail. Needs a ManageSieve server (RFC 5804)'';
          host = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = "ManageSieve server host name. Defaults to the IMAP host.";
          };
          port = lib.mkOption {
            type = lib.types.port;
            default = 4190;
            description = "ManageSieve server port.";
          };
          tls = lib.mkOption {
            type = lib.types.enum [
              "tls"
              "starttls"
              "plain"
            ];
            default = "starttls";
            description = "How the ManageSieve connection is encrypted.";
          };
        };
        cache = lib.mkOption {
          type = lib.types.enum [
            "full"
            "metadata"
            "off"
          ];
          default = "full";
          description = ''
            The encrypted local cache. `full` keeps every message body,
            prefetched in the background; `metadata` keeps listings, so they
            survive restarts and work offline, and fetches bodies on open.
            Without a cacheKey* option, mailfs generates a key file beside the
            cache.
          '';
        };
      }
      // lib.concatMapAttrs (prefix: use: secretOptions prefix use name) uses;
    };

  /**
    The config.toml table of one account.
  */
  toToml =
    name: a:
    lib.filterAttrs (_: v: v != null) (
      {
        inherit (a) user from cache;
        imap_host = a.imap.host;
        imap_port = a.imap.port;
        imap_tls = a.imap.tls;
        smtp_host = a.smtp.host;
        smtp_port = a.smtp.port;
        smtp_tls = a.smtp.tls;
      }
      // lib.optionalAttrs a.sieve.enable {
        sieve = true;
        sieve_host = a.sieve.host;
        sieve_port = a.sieve.port;
        sieve_tls = a.sieve.tls;
      }
      // lib.concatMapAttrs (prefix: use: secretToml prefix use name a) uses
    );

  /**
    systemd service settings that load every account's credentials.
  */
  credentials =
    accounts:
    let
      load =
        suffix:
        lib.concatLists (
          lib.mapAttrsToList (
            name: a:
            lib.concatLists (
              lib.mapAttrsToList (
                prefix: use:
                lib.optional (a."${prefix}${suffix}" != null) "${use.credential name}:${a."${prefix}${suffix}"}"
              ) uses
            )
          ) accounts
        );
    in
    {
      LoadCredential = load "CredentialFile";
      LoadCredentialEncrypted = load "CredentialEncryptedFile";
    };

  /**
    Per account: exactly one password backend, at most one cache key backend.
  */
  assertions =
    prefix: accounts:
    lib.concatLists (
      lib.mapAttrsToList (
        name: a:
        lib.mapAttrsToList (
          option: use:
          let
            n = lib.length (setBackends option a);
            choices = lib.concatMapStringsSep ", " (b: "${option}${b}") backends;
          in
          {
            assertion = if use.required then n == 1 else n <= 1;
            message = "${prefix}.accounts.${name}: set ${
              if use.required then "exactly" else "at most"
            } one of ${choices}.";
          }
        ) uses
      ) accounts
    );

  /**
    Option names of the backends that need a session bus, for the NixOS
    service to refuse.
  */
  sessionBusOptions = lib.mapAttrsToList (prefix: _: "${prefix}SecretService") uses;
}
