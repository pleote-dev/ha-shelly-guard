<p align="center">
  <img src="images/icon.png" alt="Shelly Guard" width="128" />
</p>

<p align="center">
  <a href="README.md">🇬🇧 English</a> · <strong>🇵🇹 Português</strong>
</p>

# Shelly Guard — Integração Personalizada para Home Assistant (HACS)

[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://www.buymeacoffee.com/pleote)

**Shelly Guard** é uma integração personalizada para o **Home Assistant** (instalável via **HACS** e configurada 100% pela interface gráfica) que protege todos os teus dispositivos **Shelly (Gen1, Gen2, Gen3 e Gen4)** contra perdas de configuração e avarias, com **backup automático versionado**, **restauro automático**, **suporte a Range Extender**, **registo de garantia** e **dashboard dedicado na barra lateral**.

---

![Shelly Guard Dashboard](images/dashboard.jpg)

---

> **Aviso de independência:** O Shelly Guard é um projeto comunitário totalmente independente. **Não** tem qualquer afiliação, patrocínio ou ligação oficial à marca **Shelly** / **Shelly Group** (Allterco Robotics) nem ao **Home Assistant**.

---

## Funcionalidades

* **Configuração 100% pela UI (HACS):** instalação via HACS e configuração direta em *Definições → Dispositivos e Serviços* (Config Flow e Opções traduzidos em Português e Inglês).
* **Backup automático versionado (1 backup automático por versão de firmware):** guarda a configuração completa de todos os Shellys integrados no Home Assistant (nomes, perfis, relés/estores, ações, scripts, schedules, webhooks e KVS). Usa um hash estável apenas dos campos configuráveis (ignorando campos voláteis como `time`/`unixtime`) para manter apenas o backup automático **mais antigo** quando não existem alterações (preservando a data/hora real desde quando a configuração está ativa). Upgrades apenas de firmware mantêm sempre o backup da versão anterior e criam 1 backup automático na nova versão; backups extra na mesma versão podem ser feitos manualmente a qualquer momento via **Backup Now**.
* **Política de Backup por Dispositivo & Predefinições Seguras:** cada dispositivo tem flags individuais para **Permitir backups**, **Backup automático ao detetar alterações** (predefinido a `Desligado` para nunca sobrescrever alterações manuais sem revisão — sinalizando antes as diferenças) e **Permitir Auto-Restore** (predefinido a `Desligado`; só atua em reset de fábrica acidental com nome standard + marcador KVS `shelly_guard` perdido, ou quando selecionado para Restore em lote).
* **Comparação Lado a Lado de Configurações:** compara qualquer backup guardado com outro snapshot ou com o estado **atual (Live)** do dispositivo lado a lado, com filtro *Mostrar apenas diferenças*, ocultação de passwords/chaves e atalhos para **Guardar Atual como Backup** ou **Restaurar Backup da Esquerda**.
* **Restauro Seguro com Verificação Prévia de Conflito de IP na LAN e Acessibilidade:** antes de restaurar um backup que altere um IP estático, o Shelly Guard verifica se o IP destino está livre na rede local (HTTP `/shelly`, portas TCP, `ping`, tabela ARP e inventário HA) e bloqueia o restauro com aviso claro se o IP já estiver em uso. Valida também previamente se o dispositivo responde e mascara credenciais nos logs de erro.
* **Hardening automático:** desativa o *factory reset* por interruptor/input (evita resets acidentais ao carregar 5× no interruptor) e garante que cada dispositivo tem nome definido.
* **Deteção de Reset & Auto-Restore:** deteta dispositivos que voltaram em modo de fábrica (exigindo nome vazio/standard `shelly*-<MAC>` e perda do marcador KVS `shelly_guard` em Gen2+, além da flag Auto-Restore ativa no dispositivo; em Gen1 notifica para restauro manual) e restaura a configuração a partir do backup (incluindo IP estático e autenticação).
* **Deteção de AP de reset via vizinhos:** se um Shelly ficar offline, pede aos Shellys Gen2+ vizinhos um `WiFi.Scan` e notifica qual o SSID de recuperação (`Shelly...`) e perto de que dispositivo está.
* **Suporte completo a Range Extender (Gen2+/Pro):**
  * Respeita `host:port` (porta NAT `mport`) em todas as operações;
  * Consulta `WiFi.ListAPClients` nos Shellys com Range Extender ativo antes de disparar falsos alertas de reset;
  * Notifica o novo endereço `host:port` do Range Extender para que o possas aplicar através da opção Reconfigurar da integração Shelly no Home Assistant.
* **Lista de Avariados & Assistente de Novos Shellys:**
  * Marca manualmente qualquer dispositivo como **Avariado** (preservando o último backup e os dados de fatura/garantia mesmo que seja removido do HA);
  * Sempre que entra **qualquer Shelly novo** no Home Assistant, abre um assistente que permite preencher logo **data de compra, garantia, loja, fatura e notas** e escolher se é um **dispositivo novo** (aplicando proteção e fazendo o primeiro backup) ou se vem **substituir um dispositivo da lista de Avariados/Offline** (restaurando automaticamente o backup no equipamento novo e arquivando o antigo como *Substituído*).
* **Menu Individual por Dispositivo (Backup Now, Restore por Backup, Comparar, Logs & Garantia):**
  * Mostra para cada Shelly a data/hora exata do último backup, o hash SHA-256 (`digest`), o número de versões guardadas, o estado da proteção contra reset por interruptor e as flags da **Política de Backup do Dispositivo**;
  * Lista todos os **Backups Guardados** (`[Auto]` / `[Manual]`, data/hora, hash e versão de firmware) com botões diretos em frente a cada backup para **Comparar**, **Simular (Dry Run)** e **Restore**, permitindo escolher exatamente qual o backup a restaurar (além da opção **Outro dispositivo / IP** para substituição de hardware ou override de IP);
  * Apresenta os **Logs Recentes do Dispositivo** (incluindo registo deduplicado quando se mantém o backup mais antigo e detalhes técnicos de ligação);
  * Guarda **data de compra**, **duração da garantia** (36 meses por defeito), **vendedor/loja**, **nº de fatura** e notas (em `/share/shelly_guard/metadata.json`), destacando loja + fatura nos dispositivos avariados para pedidos de RMA.
* **Menu de Configurações Globais (Retenção & Alterações em Massa):**
  * Permite definir o **Máximo de backups por dispositivo** (`1–100`) diretamente nas Configurações Globais;
  * Botões individuais **Aplicar a Todos** (com opção de **Simular / Dry Run**) para **DNS** e **Gateway** (apenas dispositivos com IP estático, ignorando DHCP e dispositivos com configuração de rede incompleta em segurança), **Proteção contra Reset por Interruptor**, **Servidor SNTP/NTP**, **Fuso Horário**, **Modo Eco**, **Shelly Cloud**, **Bluetooth (BLE · Gen2+)** e **Descoberta Local (mDNS)**.
* **Dashboard dedicado na barra lateral para Administradores (`Shelly Guard`):**
  * Painel lateral, endpoints HTTP e serviços restritos a administradores, com tradução automática **Português / Inglês** consoante o idioma do utilizador no Home Assistant;
  * Atalhos no cabeçalho para **Config. Globais**, **Reload**, **Backup** e **Restore** aplicados aos dispositivos selecionados (pedindo para selecionar quando nenhum está marcado), e **Check Completo** (verifica o estado e sinaliza diferenças sem sobrescrever backups);
  * KPIs compactos e clicáveis (**Backup / Dispositivos**, **Problemas / Dif.**, Online, Offline, Avariados, Upgrades, Range Extender), filtros rápidos, pesquisa em tempo real, seleção múltipla com ações em lote, **colunas ordenáveis e redimensionáveis com persistência por utilizador/dispositivo**, barras de deslocação finas, mensagens amigáveis clicáveis em dispositivos offline que abrem diretamente os logs, links `http://host:port` e botões **Upgrade** / **Check**.
* **Integrações opcionais:** sincronização de nomes/áreas com **NetAlertX** (configurável nas Opções), auditoria de scripts/webhooks duplicados e gestão de reservas DHCP em routers **ASUS** (usando credenciais opcionais configuradas nas Opções).

---

## Instalação via HACS (Recomendado)

Clica no botão abaixo para abrir o repositório diretamente no HACS da tua instância Home Assistant:

[![Abrir repositório no HACS do teu Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=pleote-dev&repository=ha-shelly-guard&category=integration)

Ou manualmente:

1. No Home Assistant, abre o **HACS** → menu **⋮** (canto superior direito) → **Repositórios personalizados**.
2. Adiciona `https://github.com/pleote-dev/ha-shelly-guard` com categoria **Integração** → **Adicionar**.
3. Procura **Shelly Guard** no HACS → **Transferir** → **Reiniciar o Home Assistant**.
4. Vai a **Definições → Dispositivos e Serviços → Adicionar integração** → procura **Shelly Guard**.
5. Escolhe as opções (pasta de backups, intervalo de verificação, `auto_restore`, `harden`, serviço de notificação opcional) e clica em **Submeter**.

O painel **Shelly Guard** aparece automaticamente na barra lateral e a entidade `sensor.shelly_guard` fica ativa.

### Instalação manual (sem HACS)
Copia a pasta `custom_components/shelly_guard` para `/config/custom_components/shelly_guard`, reinicia o Home Assistant e adiciona a integração em **Definições → Dispositivos e Serviços**.

---

## Serviços disponíveis

| Serviço | Descrição |
| --- | --- |
| `shelly_guard.check` | Verifica todos os Shellys, aplica *hardening*, resolve Range Extender / resets e atualiza backups. |
| `shelly_guard.check_device` | Executa check, *hardening* e backup de um único dispositivo (`mac: "AABBCCDDEEFF"`), protegendo o backup se detetar modo de fábrica. |
| `shelly_guard.backup_all` | Faz backup imediato de todos os dispositivos Shelly. |
| `shelly_guard.backup_device` | Faz backup imediato de um único Shelly (`mac`, `force` opcional), criando nova versão datada sempre que mudam parâmetros. |
| `shelly_guard.restore` | Restaura um dispositivo a partir do backup (`mac`, `version` opcional, `host` opcional, `dry_run: true\|false`, `backup_mac` para clonar em substituição). |
| `shelly_guard.scan` | Pede aos Shellys Gen2+ online um `WiFi.Scan` à procura de APs de reset. |
| `shelly_guard.audit` | Lista (e com `fix: true` remove) scripts e webhooks duplicados em Gen2+. |
| `shelly_guard.router_dhcp` | Compara/adiciona reservas DHCP num router ASUS (ignora clientes em Range Extender). |
| `shelly_guard.sync_netalertx` | Envia nomes e áreas do HA para o NetAlertX (se configurado nas Opções). |
| `shelly_guard.set_metadata` | Guarda data de compra, garantia, vendedor, nº de fatura e notas de um dispositivo. |
| `shelly_guard.set_lifecycle` | Marca um dispositivo como `active`, `faulty` (avariado) ou `replaced` (substituído). |
| `shelly_guard.set_backup_flags` | Configura por dispositivo as flags `backup_enabled`, `auto_backup_on_change` e `auto_restore_enabled`. |
| `shelly_guard.confirm_new_device` | Confirma um Shelly recém-detetado como dispositivo novo. |
| `shelly_guard.replace_device` | Restaura o backup de `old_mac` para `new_mac` e arquiva o dispositivo antigo como substituído. |
| `shelly_guard.apply_global_setting` | Aplica uma configuração global (`dns`, `gateway`, `disable_switch_reset`, `sntp_server`, `timezone`, `eco_mode`, `cloud_enabled`, `ble_enabled`, `discoverable`) em todos os Shellys ativos acessíveis (suporta `dry_run`). |
| `shelly_guard.reload` | Recarrega a integração Shelly Guard. |

---

## Notas sobre Range Extender

* Nos Shelly Gen2/Pro, o **Range Extender** usa NAT (`192.168.33.0/24`) e expõe cada cliente numa porta dedicada do Shelly host (`http://<IP_HOST>:<mport>`).
* Para manter a porta `mport` estável após reinícios, recomenda-se definir um **IP estático** na sub-rede `192.168.33.x` no Shelly cliente e desativar o seu AP próprio.
* Se um Shelly mudar de ligação direta para Range Extender (ou mudar de `mport`), o Shelly Guard deteta-o automaticamente via `WiFi.ListAPClients` e notifica-te com o novo `host:port` para o aplicares na opção Reconfigurar da integração Shelly.

---

## ☕ Apoiar o projeto

Se o Shelly Guard protegeu os teus dispositivos ou te foi útil, considera apoiar o desenvolvimento contínuo:

[![Buy Me A Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://www.buymeacoffee.com/pleote)

---

## Licença

MIT — ver [LICENSE](LICENSE).
