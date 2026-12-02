{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.programs.mailfs;
in
{
  options.programs.mailfs = {
    enable = lib.mkEnableOption ''
      mailfs system support: the setuid fusermount3 that an unprivileged FUSE
      mount needs, and the package. Accounts are configured per user, in the
      home-manager module'';

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.mailfs or (pkgs.callPackage ./package.nix { });
      defaultText = lib.literalExpression "pkgs.mailfs";
      description = "The mailfs package to install.";
    };
  };

  config = lib.mkIf cfg.enable {
    programs.fuse.enable = true;
    environment.systemPackages = [ cfg.package ];
  };
}
