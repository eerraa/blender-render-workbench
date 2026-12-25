# Blender Render Workbench (`brw`)

Autodesk Fusion · KiCad 등에서 내보낸 **STEP / IGES / GLB / OBJ / FBX / USD / STL** CAD·3D 어셈블리를 **Blender Cycles**로 포토리얼하게 스튜디오 렌더링하기 위한 범용 **CLI (`brw`) + MCP (`brw-mcp`) + 안전한 세션 한정 Live GUI 브리지** 워크벤치입니다.

> **English README:** [README.md](README.md) · [보안 정책](SECURITY.md) · [기여 안내](CONTRIBUTING.md) · [변경 기록](CHANGELOG.md) · [진입 스킬 (SKILL.md)](skills/brw/SKILL.md)

## 핵심 아키텍처

```text
STEP / IGES / GLB / OBJ / FBX / USD / STL (+ 선택 추가 어셈블리)
        │
        ▼ (서브프로세스 격리 cascadio OpenCASCADE 테셀레이션, 원본 보존)
<user_data_dir>/brw/runs/<name>/
  ├── original/          (원본 CAD 읽기 전용 복제본)
  ├── generated/         (도메인 확장이 생성한 메시 예: 키캡·데칼)
  ├── parts.json         (감지된 파트 목록 및 메시 경로)
  ├── recipe.json        (단일 진실: 조명·HDRI·PBR 재질·카메라·확장 메타)
  ├── scene.blend        (언제든 Blender GUI에서 열어 확인)
  ├── logs/              (MCP에서 실패한 최근 렌더 10건의 전체 Blender 로그)
  └── renders/           (preview_*.png / final_*.png)
        │
        ├──▶ CLI (`brw`) & MCP (`brw-mcp`)
        │       └── Headless Blender Cycles (--background --factory-startup --disable-autoexec)
        │              OPTIX -> CUDA -> HIP -> ONEAPI -> METAL -> CPU + OIDN
        │
        └──▶ 세션 한정 Live Bridge (`brw open <run> --live` / MCP `open_scene`)
                └── 임시 포트 127.0.0.1:0 + 256-bit 세션 토큰 (전역 애드온 오염·exec 없음)
                    읽기 전용 뷰포트 구도를 `recipe.json`으로 역동기화 (`live-sync-camera`)
```

## 지원 플랫폼 매트릭스

| 플랫폼 | 상태 | 비고 |
| :--- | :---: | :--- |
| **Windows x64** | **공식 지원** | STEP 변환 + Blender 5.3 Cycles CPU/OIDN 및 NVIDIA OptiX 실측 검증 |
| **macOS arm64 (Apple Silicon)** | **실험 지원** | `cascadio` 휠 + `METAL`/CPU 폴백 구현 (실기 CI 추가 예정) |
| **Linux x64 / arm64 (glibc)** | **실험 지원** | `cascadio` `cp312-abi3` 휠 + GPU/CPU 폴백 |
| **Windows ARM64 / musl Linux / Intel Mac (Blender 5.x)** | **미지원** | 업스트림 바이너리 제약 |

요구 환경: **Python 3.12+**, **`uv`**, **Blender 4.2 LTS+** (Blender 5.3 검증 완료).

## 설치

```bash
# 최종 사용자 설치 (권장)
uv tool install git+https://github.com/eerraa/blender-render-workbench.git
brw doctor
brw assets fetch-hdris   # 선택: Poly Haven CC0 2K 스튜디오 HDRI 4종 검증 다운로드
```

로컬 개발/기여자 설치(Windows PowerShell 7+):

```powershell
git clone https://github.com/eerraa/blender-render-workbench.git
cd blender-render-workbench
pwsh -NoProfile -File setup.ps1 -DownloadHdris -Dev
.\brw.ps1 doctor
```

> **보안 원칙:** 설치 스크립트는 Blender 전역 설정(`save_userpref()`)이나 에이전트 전역 MCP 설정 파일을 자동으로 변조하지 않습니다.

## MCP 설정 스니펫 출력

```bash
brw mcp config --client claude --scope user
brw mcp config --client codex --scope user
brw mcp config --client generic   # Antigravity, Pi, Cursor, VS Code용 표준 mcpServers JSON
```

- `brw-mcp`는 **`live_exec` 없이** 정제된 **13개 도구**만 제공합니다(`doctor`, `catalog`, `create_run`, `add_assembly`, `remove_assembly`, `inspect_run`, `update_recipe`, `set_material_group`, `render`, `render_status`, `open_scene`, `live_status`, `live_sync_camera`).
- 빠른 프리뷰는 `render(mode="preview")`, 고해상도/멀티앵글 최종 컷은 타임아웃을 피하기 위해 `render(mode="final", background=True)` → `render_status(job_id)`(또는 `cancel=True`)를 사용하세요.
- `render`는 PNG 파일 경로를 반환하므로 에이전트의 이미지/파일 뷰어 도구로 실제 PNG를 확인하며 2~3회 반복 보정합니다.

- 호출이 실패하면 CLI와 같은 까닭과 고를 수 있는 값을 돌려줍니다. 예상하지 못한 오류는 종류와 소스 위치도 알려 주며, 자세한 추적 기록은 서버의 stderr에 남습니다.
- 렌더가 실패하면(기다리는 렌더와 `background=True` 모두) 까닭이 먼저 오고, 이어서 `runs/<name>/logs/`에 남은 전체 Blender 로그의 경로와 로그 내용이 옵니다(12,000자를 넘으면 끝부분만).

### 켜는 명령에서 폴더 정하기

`brw-mcp`는 CLI와 같은 폴더를 씁니다. 그런데 MCP 클라이언트 중에는 환경 변수를 넘기지 않거나 서버마다 빈 사용자 폴더를 주는 것이 있습니다. 그러면 기존 실행, `config.toml`, HDRI가 보이지 않고 새 결과도 그 폴더에 남습니다. 이때는 켜는 명령에 폴더를 적습니다.

```bash
brw-mcp --workspace "D:\renders" --config-dir "D:\brw\config" --cache-dir "D:\brw\cache" --runtime-dir "D:\brw\live"
```

| 옵션 | 대신하는 환경 변수 | 담는 것 |
| :--- | :--- | :--- |
| `--workspace` | `BRW_WORKSPACE` | 실행 폴더와 렌더 결과 |
| `--config-dir` | `BRW_CONFIG_DIR` | `config.toml`, `profiles/`, `materials/` |
| `--cache-dir` | `BRW_CACHE_DIR` | `assets/` 안의 HDRI (Windows에서는 `--runtime-dir`이 없으면 Live Bridge 연결 정보도) |
| `--runtime-dir` | `BRW_RUNTIME_DIR` | Live Bridge 연결 정보. 접속 토큰이 들어 있으므로 내 계정만 읽을 수 있는 폴더로 정하세요 |

모두 선택 사항이며 절대 경로로 적습니다. 적지 않은 것은 환경 변수, `config.toml`, OS 기본값을 그대로 따릅니다. `brw mcp config --client <client> --pin-dirs`는 지금 CLI가 쓰는 폴더를 적은 스니펫을 출력합니다(다른 실행 폴더는 `brw --workspace <dir> mcp config ...`). 실제로 쓰는 폴더는 `doctor` 도구로 확인할 수 있습니다. CLI와 다른 폴더를 정했다면 `brw`를 쓸 때도 같은 환경 변수를 정하세요. 예를 들어 `brw assets fetch-hdris`에는 `BRW_CACHE_DIR`이 필요합니다.

## 도메인 워크플로우 확장 (예: 키캡·데칼·라벨)

`blender-render-workbench` 코어는 100% 범용 CAD 워크벤치로 유지되며, 특정 도메인 확장(예: 기계식 키보드 키캡 배치)은 코어를 포크하지 않고 **Tier-1 공개 Python SDK** 위에서 독립 패키지/CLI로 깔끔하게 구현할 수 있습니다.

- `brw.get_run(run_name)` (부작용 없는 순수 읽기), `brw.tessellate_step(...)` · `brw.tessellate_batch(items)` (단일 격리 워커 고속 배치 테셀레이션)
- `brw.add_assembly(..., overwrite=True)` (`runs/<name>/generated/` 파일 직접 참조 + 실패 시 `.trash` 원자적 롤백)
- `brw.set_material_rules(run_name, rules, group="<ext>", position="first")`, `brw.set_extension_data(run_name, "<ext>", {...}, merge=True)`
- `brw render --tag <variant>` / `render(..., output_tag=...)`로 A/B 마감·컬러웨이 비교 시 기존 PNG 덮어쓰기 방지
- `<user_config_dir>/brw/{materials,profiles}/*.json` 사용자 오버레이

## 라이선스 및 보안

복합 라이선스: `MIT AND GPL-3.0-or-later AND CC0-1.0`

- CLI · MCP · 코어 라이브러리(`src/brw/*.py`): **MIT** ([LICENSES/MIT.txt](LICENSES/MIT.txt), [LICENSE](LICENSE))
- Blender `bpy` 런타임 스크립트(`src/brw/blender_runtime/*.py`): **GPL-3.0-or-later** ([LICENSES/GPL-3.0-or-later.txt](LICENSES/GPL-3.0-or-later.txt))
- 내장 프로필·재질 프리셋·카탈로그(`src/brw/data/**`): **CC0-1.0** ([LICENSES/CC0-1.0.txt](LICENSES/CC0-1.0.txt))
- 상세 위협 모델 및 구버전 애드온 제거 안내는 [SECURITY.md](SECURITY.md)와 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)를 참고하세요.
