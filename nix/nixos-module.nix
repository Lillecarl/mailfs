{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.mailfs;
  accounts = import ./accounts.nix { inherit lib; };
  defaultPackage = pkgs.mailfs or (pkgs.callPackage ./package.nix { });
  configFile = (pkgs.formats.toml { }).generate "mailfs.toml" {
    accounts = lib.mapAttrs accounts.toToml cfg.accounts;
  };
  fusermount = "/run/wrappers/bin/fusermount3";
in
{
  options.programs.mailfs = {
    enable = lib.mkEnableOption ''
      mailfs system support: the setuid fusermount3 that an unprivileged FUSE
      mount needs, and the package. Accounts then go in the home-manager
      module'';

    package = lib.mkOption {
      type = lib.types.package;
      default = defaultPackage;
      defaultText = lib.literalExpression "pkgs.mailfs";
      description = "The mailfs package to install.";
    };
  };

  options.services.mailfs = {
    enable = lib.mkEnableOption ''
      mailfs as a system service under its own user. The accounts' passwords
      and the paused-mode journal are then out of reach of the users the mount
      serves: their processes can read mail through the mount, but cannot read
      the credential or start a mailfs of their own with it'';

    package = lib.mkOption {
      type = lib.types.package;
      default = defaultPackage;
      defaultText = lib.literalExpression "pkgs.mailfs";
      description = "The mailfs package.";
    };

    mountPoint = lib.mkOption {
      type = lib.types.str;
      default = "/run/mailfs";
      description = ''
        Where to mount, created for the service user. Point a symlink at it
        from a home directory, for example with home-manager's
        `home.file."mail".source = config.lib.file.mkOutOfStoreSymlink "/run/mailfs";`.
      '';
    };

    allowedUsers = lib.mkOption {
      type = lib.types.nonEmptyListOf lib.types.str;
      example = [ "alice" ];
      description = ''
        Users who may use the mount; mailfs refuses every other uid. Files
        show the first one as owner.
      '';
    };

    paused = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Start every account paused; see the home-manager option of the same name.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "mailfs";
      description = "The user mailfs runs as. Created when left at the default.";
    };

    accounts = lib.mkOption {
      type = lib.types.attrsOf (lib.types.submodule accounts.module);
      default = { };
      description = ''
        IMAP/SMTP accounts. Prefer passwordCredentialFile or
        passwordCredentialEncryptedFile: systemd reads those as root, so the
        file need not be readable by anyone else.
      '';
    };
  };

  config = lib.mkMerge [
    (lib.mkIf config.programs.mailfs.enable {
      programs.fuse.enable = true;
      environment.systemPackages = [ config.programs.mailfs.package ];
    })

    (lib.mkIf cfg.enable {
      assertions = [
        {
          assertion = cfg.accounts != { };
          message = "services.mailfs: configure at least one account.";
        }
      ]
      ++ accounts.assertions "services.mailfs" cfg.accounts
      ++ lib.concatLists (
        lib.mapAttrsToList (
          name: a:
          map (option: {
            assertion = a.${option} == null;
            message = "services.mailfs.accounts.${name}: ${option} needs a session bus; a system service has none.";
          }) accounts.sessionBusOptions
        ) cfg.accounts
      );

      # allow_other lets the allowed users in; mailfs itself refuses the rest.
      programs.fuse = {
        enable = true;
        userAllowOther = true;
      };

      users.users = lib.mkIf (cfg.user == "mailfs") {
        mailfs = {
          isSystemUser = true;
          group = "mailfs";
        };
      };
      users.groups = lib.mkIf (cfg.user == "mailfs") { mailfs = { }; };

      # fusermount3 mounts only on a directory its caller may write.
      systemd.tmpfiles.settings.mailfs.${cfg.mountPoint}.d = {
        user = cfg.user;
        group = config.users.users.${cfg.user}.group;
        mode = "0700";
      };

      systemd.services.mailfs = {
        description = "mailfs: IMAP accounts as a filesystem";
        wantedBy = [ "multi-user.target" ];
        wants = [ "network-online.target" ];
        after = [
          "network-online.target"
          "systemd-tmpfiles-setup.service"
        ];
        restartTriggers = [ configFile ];
        # fusermount3 from /run/wrappers, the setuid one.
        path = [ "/run/wrappers" ];

        # No sandboxing, deliberately. The mount must land in the host's mount
        # namespace, which rules out every option that gives the unit its own
        # (ProtectSystem, PrivateTmp, ...). The setuid fusermount3 rules out
        # NoNewPrivileges and the options that imply it (SystemCallFilter,
        # RestrictNamespaces, ...). The isolation here is the separate uid.
        serviceConfig = accounts.credentials cfg.accounts // {
          User = cfg.user;
          Group = config.users.users.${cfg.user}.group;
          StateDirectory = "mailfs";
          StateDirectoryMode = "0700";
          UMask = "0077";
          ExecStartPre = "-${fusermount} -u -q -z -- ${lib.escapeShellArg cfg.mountPoint}";
          ExecStart = lib.escapeShellArgs (
            [
              (lib.getExe cfg.package)
              "--config"
              "${configFile}"
              "--state-dir"
              "/var/lib/mailfs"
            ]
            ++ lib.concatMap (u: [
              "--allow-user"
              u
            ]) cfg.allowedUsers
            ++ lib.optional cfg.paused "--paused"
            ++ [ cfg.mountPoint ]
          );
          ExecStopPost = "-${fusermount} -u -q -z -- ${lib.escapeShellArg cfg.mountPoint}";
          # mailfs says READY=1 once mounted, so start returns with the mount up.
          Type = "notify";
          NotifyAccess = "main";
          Restart = "on-failure";
          RestartSec = 10;
        };
      };
    })
  ];
}
