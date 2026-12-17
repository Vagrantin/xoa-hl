# Optional runtime only. No service is installed or enabled by this package.
%global debug_package %{nil}
%global __os_install_post %{nil}
%define _binary_payload w2.xzdio

Name:           xoa-hl-goose
Version:        1.56.0
Release:        1.xcpng8.3%{?dist}
Summary:        Optional pinned goose runtime for XOA-HL
License:        Apache-2.0
URL:            https://github.com/aaif-goose/goose
ExclusiveArch:  x86_64
AutoReqProv:    no
Requires:       xoa-hl
Source0:        goose-x86_64-unknown-linux-musl.tar.bz2
Source1:        goose-LICENSE
Source2:        GOOSE_RUNTIME.json
Source3:        xoa-hl-assistant.json
Source4:        xoa-hl-run-read-chat.py
Source5:        xoa-hl-mcp-read-proxy.mjs
Source6:        xoa-hl-mcp-network.mjs
Source7:        xoa-hl-read-chat.recipe.json
Source8:        xoa-hl-LICENSE
Source9:        xoa-hl-create-vm.schema.json
Source10:       xoa-hl-proposals.py
Source11:       assistant-panel.mjs
Source12:       assistant-locales.mjs
Source13:       assistant-panel.css
Source14:       xoa-hl-create-mcp.py
Source15:       assistant-chat.mjs
Source16:       xoa-hl-xo-inventory.mjs
Source17:       xoa-hl-proposal-command.py
Source18:       xoa-hl-xo-bridge.mjs
Source19:       xoa-hl-vm-create-params.mjs
Source20:       xoa-hl-laya-engine.py
Source21:       assistant-app.mjs
Source22:       assistant-main.mjs
Source23:       assistant-index.html
Source24:       xoa-hl-laya-setup.sh
Source25:       xoa-hl-laya.service
Source26:       laya-requirements.lock
Source27:       laya-checkpoint.sha256
Source28:       xo-server-assistant.toml
Source29:       xoa-hl-laya-serve.py
Source30:       xoa-hl-slm.py
Source31:       xoa-hl-build-agent.py
Source32:       xoa-hl-build-job.mjs
Source33:       xoa-hl-slm-setup.sh
Source34:       xoa-hl-slm.service
Source35:       slm-model.json
# Built by CI from the pin in SOURCES/slm/llama-cpp.json (scripts/build-llama-server.sh).
Source36:       xoa-hl-llama-server.tar.xz
Source37:       assistant-theme.mjs

%description
Pinned upstream goose CLI for experimental local XOA-HL assistant work.
Installed separately from the XOA-HL payload, disabled by default, without
models, credentials, a daemon or an automatic start action.

%package -n xoa-hl-assistant
Summary:        Optional VM assistant for XOA-HL, disabled by default
License:        AGPLv3
Requires:       python3
Requires:       (nodejs >= 2:24 with nodejs < 2:25)
Requires:       openssh-clients
Requires:       libgomp

%description -n xoa-hl-assistant
Plain-language VM requests for XOA-HL administrators. A local small language
model (llama.cpp, CPU only) reads the request, Laya checks every step, and
after human approval the assistant creates the VM, installs it with cloud-init
and tests it until it works. Installs the assistant page, the XO bridge, the
llama-server runtime and the Laya and model setup commands with disabled
loopback services. No model is downloaded and nothing is enabled until an
administrator runs the setups.

%prep
%setup -q -c -T
# CI verifies Source0 against GOOSE_RUNTIME.json and validates archive members
# before rpmbuild. Extract only the expected regular executable.
tar -xjf %{SOURCE0} ./goose
cp %{SOURCE1} LICENSE
cp %{SOURCE8} PROJECT-LICENSE

%build
# Released musl executable: deliberately not rebuilt or downloaded by RPM scripts.

%install
install -D -m 755 goose %{buildroot}/usr/libexec/xoa-hl/goose
install -D -m 644 %{SOURCE2} %{buildroot}/usr/share/xoa-hl/goose/runtime.json
install -D -m 644 %{SOURCE3} %{buildroot}/etc/xoa-hl/assistant.json
install -D -m 755 %{SOURCE4} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-run-read-chat.py
install -D -m 644 %{SOURCE5} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-mcp-read-proxy.mjs
install -D -m 644 %{SOURCE6} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-mcp-network.mjs
install -D -m 644 %{SOURCE7} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-read-chat.recipe.json
install -D -m 644 %{SOURCE9} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-create-vm.schema.json
install -D -m 644 %{SOURCE10} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-proposals.py
# Served by xo-server, whose static handler knows .js but not .mjs: rename and fix imports.
for pair in %{SOURCE11}:panel %{SOURCE12}:locales %{SOURCE15}:chat %{SOURCE21}:app %{SOURCE22}:main %{SOURCE37}:theme; do
  sed "s/\.mjs'/.js'/g" "${pair%%:*}" > assistant-${pair##*:}.js
  install -D -m 644 assistant-${pair##*:}.js %{buildroot}/usr/share/xoa-hl/assistant-ui/${pair##*:}.js
done
install -D -m 644 %{SOURCE13} %{buildroot}/usr/share/xoa-hl/assistant-ui/panel.css
install -D -m 644 %{SOURCE23} %{buildroot}/usr/share/xoa-hl/assistant-ui/index.html
install -D -m 644 %{SOURCE14} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-create-mcp.py
install -D -m 644 %{SOURCE16} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-xo-inventory.mjs
install -D -m 644 %{SOURCE17} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-proposal-command.py
install -D -m 644 %{SOURCE18} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-xo-bridge.mjs
install -D -m 644 %{SOURCE19} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-vm-create-params.mjs
install -D -m 644 %{SOURCE20} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-laya-engine.py
install -D -m 755 %{SOURCE24} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-laya-setup
install -D -m 644 %{SOURCE29} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-laya-serve.py
# Unit template only; xoa-hl-laya-setup installs it when an administrator opts in.
install -D -m 644 %{SOURCE25} %{buildroot}/usr/share/xoa-hl/laya/xoa-hl-laya.service
install -D -m 644 %{SOURCE26} %{buildroot}/usr/share/xoa-hl/laya/requirements.lock
install -D -m 644 %{SOURCE27} %{buildroot}/usr/share/xoa-hl/laya/checkpoint.sha256
install -D -m 644 %{SOURCE28} %{buildroot}/etc/xo-server/config.z-xoa-hl-assistant.toml
install -D -m 644 %{SOURCE30} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-slm.py
install -D -m 644 %{SOURCE31} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-build-agent.py
install -D -m 644 %{SOURCE32} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-build-job.mjs
install -D -m 755 %{SOURCE33} %{buildroot}/usr/libexec/xoa-hl/assistant/xoa-hl-slm-setup
install -D -m 644 %{SOURCE34} %{buildroot}/usr/share/xoa-hl/slm/xoa-hl-slm.service
install -D -m 644 %{SOURCE35} %{buildroot}/usr/share/xoa-hl/slm/model.json
mkdir -p %{buildroot}/usr/libexec/xoa-hl/assistant
tar -C %{buildroot}/usr/libexec/xoa-hl/assistant -xJf %{SOURCE36} llama

%files
%license LICENSE
/usr/libexec/xoa-hl/goose
/usr/share/xoa-hl/goose/runtime.json

%files -n xoa-hl-assistant
%license PROJECT-LICENSE
/usr/libexec/xoa-hl/assistant
/usr/share/xoa-hl/assistant-ui
/usr/share/xoa-hl/laya
/usr/share/xoa-hl/slm
%config(noreplace) /etc/xoa-hl/assistant.json
%config(noreplace) /etc/xo-server/config.z-xoa-hl-assistant.toml
