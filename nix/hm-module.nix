{
  config,
  lib,
  pkgs,
  ...
}@args:

let
  cfg = config.services.mailfs;
  # Special arguments of home-manager's NixOS and nix-darwin modules, absent
  # standalone. Not `osConfig ? null` in the signature: the module system
  # then looks the name up in _module.args, and standalone that throws.
  osConfig = args.osConfig or null;
  osClass = args.osClass or null;
  # Only a NixOS host can be asked. Standalone, the setuid fusermount3 is the
  # distribution's business, out of sight of this evaluation.
  hostHasFusermount =
    osClass != "nixos" || osConfig == null || osConfig.security.wrappers ? fusermount3;
  accounts = import ./accounts.nix { inherit lib; };
  configFile = (pkgs.formats.toml { }).generate "mailfs.toml" {
    accounts = lib.mapAttrs accounts.toToml cfg.accounts;
  };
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
      type = lib.types.attrsOf (lib.types.submodule accounts.module);
      default = { };
      description = ''
        IMAP/SMTP accounts. The attribute name is the directory name.

        This service runs as the user, so every process of the user can read
        what it reads. For a password the user's processes cannot read, use
        the NixOS service (services.mailfs in the NixOS module) instead.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.accounts != { };
        message = "services.mailfs: configure at least one account.";
      }
      {
        assertion = hostHasFusermount;
        message = ''
          services.mailfs: this NixOS host has no setuid fusermount3, so the
          mount would fail with "Operation not permitted". Enable it in the
          NixOS configuration: programs.mailfs.enable = true (from mailfs's
          NixOS module) or programs.fuse.enable = true.'';
      }
    ]
    ++ accounts.assertions "services.mailfs" cfg.accounts;

    home.packages = [ cfg.package ];
    xdg.configFile."mailfs/config.toml".source = configFile;

    systemd.user.services.mailfs = {
      Unit = {
        Description = "mailfs: IMAP accounts as a filesystem";
        After = [ "network-online.target" ];
        Wants = [ "network-online.target" ];
        X-Restart-Triggers = [ "${configFile}" ];
      };
      Service = accounts.credentials cfg.accounts // {
        ExecStartPre = [
          # A mount left by a crash makes the mountpoint unusable; clear it first.
          "-${cfg.fusermount} -u -q -z -- ${lib.escapeShellArg cfg.mountPoint}"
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
        ExecStopPost = "-${cfg.fusermount} -u -q -z -- ${lib.escapeShellArg cfg.mountPoint}";
        # mailfs says READY=1 once mounted, so start returns with the mount up.
        Type = "notify";
        NotifyAccess = "main";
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
