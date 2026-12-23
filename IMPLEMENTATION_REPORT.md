# Registro de implementação — refatoração CIDI v1.0 (pipeline 1.0.0)

## Requisitos

| Requisitos | Estado | Observação |
|---|---|---|
| RF-01 a RF-16 | Implementado, testado | Ver limites de RF-01 abaixo |
| RF-17 | Implementado, testado em rasters sintéticos | Sem medição nova em raster grande |
| RF-18 a RF-23 | Implementado, testado | |
| RF-24 | Implementado | Cobertura de docstrings não verificada por ferramenta |
| RF-25 | Implementado, **parcialmente testado** | Testado sem repositório Git; leitura de commit real não testada |

RF-01: DEM, área piloto, interseção e ferramentas são validados antes de qualquer remoção ou escrita.

## Testes executados

- `pytest`: 224 aprovados (Python 3.12; rasterio 1.5 e geopandas 1.2), incluindo os marcados `wbt` (WhiteboxTools v2.0.0).
- Versões do `environment.yml` (rasterio 1.4.4, geopandas 1.1.4, pyproj 3.7.2, pytest 8): 224 aprovados.
- Comparação com o código anterior (v0.3.0), dados sintéticos, `ESRI:102033`, `breach_least_cost` + `fill_remaining`,
  HAND e REM: os 10 rasters são idênticos pixel a pixel (grade, CRS, nodata, tipo e valores).

## Não executado

- Execução com os dados reais de `config/example.yaml` e `config/amazon_basin.yaml`.
- Criação do ambiente via conda (as versões foram instaladas com pip).
- WhiteboxTools diferente de 2.0.0 (DP-01 e DP-05 continuam abertas).
- Validação científica (DP-02).
- Exemplo sintético: metadados em `docs/example/`; os rasters não são incluídos e podem ser gerados com `config/synthetic.yaml`.

## Organização

O CIDI pede organização por responsabilidades e um módulo por índice, sem desenhar a árvore. Adotada:
`preparation/`, `hydrology/`, `indices/`, `execution/` e `common/`, com `config.py` e `pipeline.py` na raiz do pacote.

## Diferenças em relação ao CIDI

- `outputs.final` e `outputs.rem` (seção 5.1) não existem: pastas fixas `hand/` e `rem/`, por instrução do responsável.
- `hand.tif` e `potential_floodplain.tif` ficam em `hand/` (o CIDI previa `intermediate/` e `final/`).
- `basins.tif` e `rem_samples.npz` permanecem em `intermediate/`, como na tabela da seção 5.

## Decisões técnicas

- Pastas `hand/` e `rem/` fixas; `outputs.final` e `outputs.rem` removidos. `hand.tif` passou de `intermediate/` para
  `hand/` (difere da tabela da seção 5 do CIDI, a pedido do responsável).
- Removidos `outputs.save_*` (retenção é opcional na seção 5.2): todos os intermediários são mantidos.
- Removidos `max_procs`, `heartbeat_seconds`, `scratch_directory`, preflight, monitoramento de memória, threads do
  GDAL/warp, CLI e empacotamento. Testes correspondentes removidos.
- Mantidos `whitebox_executable` (agora exclusivo quando informado) e `whitebox_version`.
- `processing.hand` / `processing.rem` de um índice não selecionado são aceitos, validados e ignorados.
- Retomada com outra seleção não apaga arquivos do índice não selecionado; registra aviso.
- Unidade de drenagem sem célula de drenagem passou de aviso a erro (seções 4.2.7 e 7.2).
- Manifesto em esquema novo: execuções da versão 0.3 não são retomadas.

## Limitações conhecidas

As de `README.md` e de `processing_summary.json`. O custo do IDW em áreas grandes continua sem medição (DP-04).
