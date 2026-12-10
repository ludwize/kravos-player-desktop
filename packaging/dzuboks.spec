%global appid net.kravos.Dzuboks

Name:           dzuboks
Version:        %{?ver}%{!?ver:1.0.0}
Release:        1%{?dist}
Summary:        Music player for your Google Drive (MP3, FLAC, offline, radio)
License:        MIT
URL:            https://github.com/ludwize/kravos-player-desktop
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  python3-devel
BuildRequires:  desktop-file-utils
BuildRequires:  libappstream-glib

Requires:       python3
Requires:       python3-gobject
Requires:       python3-requests
Requires:       gtk4
Requires:       libadwaita >= 1.5
Requires:       libsecret
# in-app updates run `pkexec dnf install`
Requires:       polkit
Requires:       gstreamer1
Requires:       gstreamer1-plugins-base
# souphttpsrc, flac, mpg123 (MP3), ID3 parsing
Requires:       gstreamer1-plugins-good
# souphttpsrc dlopens libsoup 3 at runtime; HTTPS radio needs a TLS backend
Requires:       libsoup3
Requires:       glib-networking
# HLS radio and AAC/M4A
Recommends:     gstreamer1-plugins-bad-free
Recommends:     gstreamer1-plugin-libav
# Chromecast (optional: the cast button explains how to add it when missing)
Recommends:     python3-chromecast

%description
Džuboks streams MP3 and FLAC from your Google Drive folders with album art, gapless
playback, a streaming cache, offline downloads and internet radio. Desktop companion
of the Android app of the same name.

%prep
%autosetup -n %{name}-%{version}

%build
# Pure Python, nothing to build.

%install
install -d %{buildroot}%{_datadir}/%{name}
cp -a kravos_player %{buildroot}%{_datadir}/%{name}/
find %{buildroot}%{_datadir}/%{name} -name '__pycache__' -prune -exec rm -rf {} +
install -Dm755 bin/dzuboks %{buildroot}%{_bindir}/dzuboks
install -Dm644 data/%{appid}.desktop %{buildroot}%{_datadir}/applications/%{appid}.desktop
install -Dm644 data/%{appid}.metainfo.xml %{buildroot}%{_metainfodir}/%{appid}.metainfo.xml
install -Dm644 data/icons/hicolor/scalable/apps/%{appid}.svg \
    %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/%{appid}.svg
install -Dm644 data/icons/hicolor/symbolic/apps/%{appid}-symbolic.svg \
    %{buildroot}%{_datadir}/icons/hicolor/symbolic/apps/%{appid}-symbolic.svg
install -Dm644 data/icons/hicolor/symbolic/apps/%{appid}-cast-symbolic.svg \
    %{buildroot}%{_datadir}/icons/hicolor/symbolic/apps/%{appid}-cast-symbolic.svg
%py_byte_compile %{python3} %{buildroot}%{_datadir}/%{name}/kravos_player

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/%{appid}.desktop
appstream-util validate-relax --nonet %{buildroot}%{_metainfodir}/%{appid}.metainfo.xml

%files
%license LICENSE
%doc README.md
%{_bindir}/dzuboks
%{_datadir}/%{name}/
%{_datadir}/applications/%{appid}.desktop
%{_metainfodir}/%{appid}.metainfo.xml
%{_datadir}/icons/hicolor/scalable/apps/%{appid}.svg
%{_datadir}/icons/hicolor/symbolic/apps/%{appid}-symbolic.svg
%{_datadir}/icons/hicolor/symbolic/apps/%{appid}-cast-symbolic.svg

%changelog
* Thu Dec 10 2026 Goran Kravos <goran@kravos.net> - 1.0.0-1
- First desktop release: Drive library, gapless playback, offline downloads, radio
