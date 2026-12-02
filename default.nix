let
  compat = import ./nix/compat.nix;
in
{
  inputs ? compat.inputs,
  system ? builtins.currentSystem,
  pkgs ? import inputs.nixpkgs {
    inherit system;
    config = { };
    overlays = [ ];
  },
}:

let
  mailfs = pkgs.callPackage ./nix/package.nix { };
in
{
  inherit mailfs;
  default = mailfs;

  shell = pkgs.callPackage ./nix/shell.nix { inherit mailfs; };
  checks = pkgs.callPackages ./nix/checks.nix { inherit mailfs; };
  formatter = pkgs.nixfmt-tree;
}
