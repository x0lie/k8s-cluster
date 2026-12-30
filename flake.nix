{
  description = "Tools for managing the home cluster";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { nixpkgs, ... }:
    let
      pkgs = nixpkgs.legacyPackages.x86_64-linux;
    in
    {
      devShells.x86_64-linux.default = pkgs.mkShellNoCC {
        packages = with pkgs; [
          fluxcd
          gitleaks
          go-task
          # `task bootstrap:apps` runs `helmfile apply`, which needs the helm-diff plugin
          (wrapHelm kubernetes-helm { plugins = [ kubernetes-helmPlugins.helm-diff ]; })
          helmfile
          kubecolor
          kubectl
          openbao
          pre-commit
          sops
          talosctl
          yq-go
        ];
      };
    };
}
