{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.mailfs;
  toml = pkgs.formats.toml { };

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

  account =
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
        # A string, never a Nix path: a path would copy the secret into the
        # world-readable store.
        passwordFile = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          example = lib.literalExpression ''config.sops.secrets."mail/${name}".path'';
          description = ''
            Absolute path of a file whose first line is the password, read at
            start. Fits sops-nix and agenix. Give it as a string.
          '';
        };
        passwordCommand = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          example = "pass show mail/${name}";
          description = "Shell command whose first output line is the password.";
        };
      };
    };

  accountToml =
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
    };

  configFile = toml.generate "mailfs.toml" { accounts = lib.mapAttrs accountToml cfg.accounts; };
in
{
  options.services.mailfs = {
    enable = lib.mkEnableOption "mailfs, a FUSE mount of IMAP accounts with an SMTP send directory";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.mailfs or (pkgs.callPackage ./package.nix { });
      defaultText = lib.literalExpression "pkgs.mailfs";
      description = "The mailfs package.";
    };

    mountPoint = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/mail";
      defaultText = lib.literalExpression ''"''${config.home.homeDirectory}/mail"'';
      description = "Where to mount. One directory per account appears under it.";
    };

    paused = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Start every account paused: changes are recorded and shown, and reach
        the server only on commit (`rm <account>/.mailfs/paused`).
      '';
    };

    fusermount = lib.mkOption {
      type = lib.types.str;
      default = "/run/wrappers/bin/fusermount3";
      description = ''
        The setuid fusermount3, used to clean up a stale mount. The default is
        where the NixOS module (programs.mailfs) puts it.
      '';
    };

    accounts = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule account);
      default = { };
      description = "IMAP/SMTP accounts. The attribute name is the directory name.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.accounts != { };
        message = "services.mailfs: configure at least one account.";
      }
    ]
    ++ lib.mapAttrsToList (name: a: {
      assertion =
        lib.length (
          lib.filter (v: v != null) [
            a.passwordFile
            a.passwordCommand
          ]
        ) == 1;
      message = "services.mailfs.accounts.${name}: set exactly one of passwordFile and passwordCommand.";
    }) cfg.accounts;

    home.packages = [ cfg.package ];
    xdg.configFile."mailfs/config.toml".source = configFile;

    systemd.user.services.mailfs = {
      Unit = {
        Description = "mailfs: IMAP accounts as a filesystem";
        After = [ "network-online.target" ];
        Wants = [ "network-online.target" ];
        X-Restart-Triggers = [ "${configFile}" ];
      };
      Service = {
        ExecStartPre = [
          # A mount left by a crash makes the mountpoint unusable; clear it first.
          "-${cfg.fusermount} -uz ${lib.escapeShellArg cfg.mountPoint}"
          "${lib.getExe' pkgs.coreutils "mkdir"} -p ${lib.escapeShellArg cfg.mountPoint}"
        ];
        ExecStart = lib.escapeShellArgs (
          [
            (lib.getExe cfg.package)
            "--config"
            "${configFile}"
          ]
          ++ lib.optional cfg.paused "--paused"
          ++ [ cfg.mountPoint ]
        );
        ExecStopPost = "-${cfg.fusermount} -uz ${lib.escapeShellArg cfg.mountPoint}";
        Restart = "on-failure";
        RestartSec = 10;
        # The setuid fusermount3 first, then what a passwordCommand may call.
        Environment = [
          "PATH=${
            lib.concatStringsSep ":" [
              "/run/wrappers/bin"
              "${config.home.profileDirectory}/bin"
              "/run/current-system/sw/bin"
              "/usr/bin"
              "/bin"
            ]
          }"
        ];
      };
      Install.WantedBy = [ "default.target" ];
    };
  };
}
