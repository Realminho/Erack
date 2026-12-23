# ERack | 전자 랙 보드 배포와 셀 상태 제어

**v31 · ESP32-S3 펌웨어 1.13.3 · Windows · MQTT 3.1.1**

ERack은 랙의 각 칸에 설치한 보드에서 센서 두 개를 읽고, 창고 제어 시스템(WCS)이 보낸 입고 상태와 RFID를 LCD에 표시합니다. 처음 설치할 때는 **Batch Uploader**로 각 보드에 위치를 지정합니다. 설치 후에는 **Controller**로 여러 랙의 연결 상태와 표시 명령을 확인하고, 시험 환경에서 입고 과정을 재현할 수 있습니다.

| 프로그램 | 담당하는 일 | 시작점 |
| --- | --- | --- |
| [Batch Uploader](Batch_Uploader_v1_10_9/erack_batch_uploader.py) | USB로 보드를 찾아 펌웨어와 위치를 기록하고, 설치된 보드에 무선 업데이트(OTA)를 배포합니다. | [RUN_BATCH_UPLOADER.bat](RUN_BATCH_UPLOADER.bat) |
| [ESP32-S3 펌웨어](Batch_Uploader_v1_10_9/firmware/ESP32_ERack_240x960/ESP32_ERack_240x960.ino) | 센서 변화와 연결 상태를 보고하고 240×960 LCD, 터치 설정, MQTT 통신과 업데이트를 처리합니다. | 보드 부팅 시 실행 |
| [Windows Controller](Windows_Controller/wcs_multi_controller.py) | 랙별 상태를 집계하고 WCS 동작을 시험합니다. 보드 식별, 위치 교환, 재부팅과 일괄 OTA도 지원합니다. | [RUN_CONTROLLER.bat](RUN_CONTROLLER.bat) |
| [Windows Monitor](Windows_Monitor/wcs_monitor_only.py) | 운영 WCS가 송수신하는 메시지를 관찰합니다. | [RUN_MONITOR.bat](RUN_MONITOR.bat) |

> **운영 중인 WCS에 연결할 때**  
> 수신만 필요한 경우 Monitor를 사용하세요. 이 버전의 Controller는 **Observe에서도** 자동 연결 후 센서 동기화와 화면 명령을 보낼 수 있습니다. 저장된 브로커 주소와 자동 연결 설정을 먼저 확인하고, 제어 시험은 운영 WCS와 분리한 브로커에서 진행하세요.

## 한 칸의 물품이 LCD에 표시되기까지

예를 들어 `ERX014` 그룹에서 `R001-F2-C3`은 R001 랙 2층 3열입니다. 이 칸에 물품을 놓으면 보드가 센서 변화를 보고합니다. WCS는 두 센서의 조합과 RFID를 바탕으로 표시할 상태를 정합니다. 아래는 Controller의 **Auto**로 같은 과정을 시험하는 예입니다.

```mermaid
sequenceDiagram
    participant B as ESP32-S3 보드
    participant M as MQTT 브로커
    participant C as Controller Auto
    B->>M: sensor 1 ON / sensor 2 ON
    M->>C: 센서별 상태와 seq
    Note over C: 두 센서가 3초 동안 ON 유지
    C->>M: display INBOUNDING
    M->>B: 파란 화면
    Note over C: 설정한 지연 후 시험 RFID 할당
    C->>M: display INBOUND + RFID
    M->>B: 초록 화면에 RFID 표시
```

**주소와 실물의 구분** · `eRackId`와 `locationCode`는 MQTT에서 셀을 찾는 주소입니다. MAC은 보드 자체를 식별합니다. 보드 두 대의 위치를 바꾸면 주소와 MAC의 대응 관계도 갱신해야 합니다. COM 포트 번호는 다시 연결할 때 바뀔 수 있습니다.

## 1. Batch Uploader

### 처음 설치하기

Windows에서 `py -3`로 실행할 수 있는 Python 3와 Tkinter가 필요합니다. 실행 배치 파일은 [Python 의존성](Batch_Uploader_v1_10_9/requirements.txt)을 설치합니다. 이 패키지에 Arduino CLI가 들어 있으며, 컴파일할 PC에는 ESP32 Arduino 코어와 `PubSubClient`도 필요합니다. 실행 시 동봉한 Arduino CLI와 기본 스케치의 헤더 폴더가 자동으로 선택됩니다.

1. **소스 확인** · `RUN_BATCH_UPLOADER.bat`를 실행합니다. [기본 스케치 폴더](Batch_Uploader_v1_10_9/firmware/ESP32_ERack_240x960/)의 INO와 헤더를 함께 사용합니다. `Batch_Uploader_v1_10_9`는 프로그램 폴더명이며 이 패키지의 기본 펌웨어 버전은 `1.13.3`입니다.
2. **보드와 칸 연결** · **USB 보드 검색**으로 COM 포트와 MAC을 읽습니다. **위치 자동 할당 (층→열)** 또는 수동 할당으로 주소를 지정하고, 표의 MAC과 실물 위치를 대조합니다. 층은 `F1–F3`, 열은 `C1–C4`입니다.
3. **빌드 확인** · 이 배포본은 Wi-Fi 기본값이 비어 있습니다. Batch Uploader에 현장 SSID와 비밀번호, 브로커 주소와 포트, 펌웨어 버전을 입력하고 **미리 컴파일**합니다. OTA를 사용할 보드에는 두 개의 앱 슬롯과 `otadata`가 있는 파티션 구성이 필요합니다.
4. **기록과 확인** · **컴파일 + 병렬 업로드 + 위치 저장**을 실행합니다. 같은 펌웨어에 보드별 식별자와 접속 설정을 담은 비휘발성 저장 영역(NVS)을 조합해 기록합니다. 먼저 한 대가 재부팅 후 올바른 주소로 `online`을 보내는지 확인한 뒤 나머지를 진행합니다.

> USB 일괄 기록은 기존 NVS 파티션을 덮어씁니다. 필요한 설정을 먼저 백업하세요. 펌웨어가 정상이고 설정만 다시 기록할 때는 **선택 보드 NVS 재설정**을 사용하고 재부팅 후 적용값을 확인하세요.

### 설치된 보드 업데이트하기

**OTA 관리**에서 현재 브로커에 **상태 MQTT 구독**을 연결하고 대상 보드를 선택합니다. PC에서 BIN을 제공하려면 내장 HTTP 파일 서버로 URL을 생성합니다. WCS에 파일이 있을 때는 해당 파일의 전체 URL을 사용합니다. 보드가 이 주소로 직접 접속할 수 있어야 합니다.

| 관측한 값 | Batch Uploader의 판정 |
| --- | --- |
| `DOWNLOADING` | 보드가 다운로드를 시작했습니다. |
| `REBOOTING` | 재부팅 후 새 연결을 기다립니다. |
| 재부팅 이후 새 `online`과 요청한 `fwVersion` 일치 | 일반 펌웨어 OTA 성공입니다. 브로커가 보관해 둔 과거 상태(retained)는 제외합니다. |
| `FAILED`, `SKIPPED`, 시간 초과 또는 버전 불일치 | 보드별 사유와 결과 CSV를 확인합니다. 이미 같은 버전인 경우도 구별합니다. |

- **펌웨어와 MAC 확인** · Uploader는 업데이트 결과와 과거 등록 MAC의 불일치를 따로 표시합니다. 위치를 교환했다면 **MAC / 위치 실시간 동기화**로 현재 보드의 `info` 응답을 대조하세요. 응답이 없거나 MAC이 충돌한 주소는 보류합니다.
- **설정만 변경** · ID를 바꾼 경우 새 토픽에서, 브로커를 옮긴 경우 새 브로커에서 재접속을 확인합니다. Wi-Fi와 브로커를 함께 변경하기 전에는 현재 연결에서 실물 매핑부터 검증합니다.
- **전송 범위** · OTA 관리 화면은 최대 200대 선택을 지원합니다. 개별 실패와 재접속 결과를 확인한 뒤 배포 범위를 넓히세요. HTTPS 다운로드 경로에는 서버 인증서 검증을 생략하는 구현이 있어 배포망과 파일 출처를 확인해야 합니다.

구현은 [USB·NVS 기록](Batch_Uploader_v1_10_9/erack_core.py), [OTA 결과 판정](Batch_Uploader_v1_10_9/ota_batch.py), [MAC과 위치 동기화](Batch_Uploader_v1_10_9/mac_sync.py)에서 확인할 수 있습니다.

## 2. ESP32-S3 펌웨어

보드는 저장된 설정을 읽어 Wi-Fi와 MQTT 브로커에 연결합니다. WCS 모드에서는 각 센서의 입력을 **독립적으로 50ms** 동안 안정화한 뒤 변화한 값을 발행합니다. 이후 **3초간 두 센서를 함께 평가**하는 단계는 Controller의 WCS 로직에서 처리합니다. 두 타이머의 역할이 다릅니다.

### MQTT 메시지

공통 주소는 `erack/board/{eRackId}/{locationCode}/`입니다. 예를 들어 위 셀의 센서 토픽은 `erack/board/ERX014/R001-F2-C3/sensor`입니다. 기본 WCS 포트는 `11883`이며 메시지는 UTF-8 JSON과 QoS 1을 사용합니다.

| 토픽 끝부분 | 방향 | 주요 데이터와 처리 |
| --- | --- | --- |
| `status` | 보드 → 브로커 | `online`과 `fwVersion` 또는 `offline`을 보관합니다. 비정상 단절 시 브로커가 유언 메시지(LWT)를 발행합니다. |
| `sensor` | 보드 → WCS | `sensorId`, `state`, `seq`로 어느 센서가 바뀌었는지 알립니다. |
| `sync` | WCS → 보드 | 빈 객체 `{}`를 받으면 두 센서의 현재값을 각각 다시 보냅니다. |
| `display` | WCS → 보드 | `refSeq`, `state`, `rfid`, `errorCode`, `blink`에 따라 LCD를 갱신합니다. |
| `ota` / `ota-state` | 관리 프로그램 → 보드 / 보드 → 관리 프로그램 | 요청한 버전과 URL을 전달하고 다운로드, 재부팅, 실패, 건너뛰기를 보고합니다. |
| `info` | 보드 → 관리 프로그램 | 확장 조회 요청에 대해 MAC과 기능 지원 정보를 응답합니다. FW 1.13.3은 `locationMove` 지원 여부를 알립니다. |

### LCD와 터치

| LCD 상태 | 배경 | 작업자가 보는 의미 |
| --- | --- | --- |
| `EMPTY` | 흰색 | 빈 칸 |
| `INBOUNDING` | 파란색 | 물품 감지 후 RFID 확인 대기 |
| `INBOUND` | 초록색 | 입고 확정, RFID 문자열 표시 |
| `ERROR` | 빨간색 | 센서 불일치 또는 WCS 오류 |
| `RESERVED` | 노란색 | 예약된 칸 |
| `DISABLED` | 검은색 | 사용 중지 |

`blink`가 켜지면 현재 표시와 검은 화면을 0.5초마다 번갈아 표시합니다. 연결 대기 중에도 검은 화면이 나타날 수 있으므로 `status`를 함께 확인합니다. 터치 설정에서는 셀 주소와 브로커를 확인하고 변경할 수 있습니다.

**터치 보정** · `SETTINGS → TOUCH TOOLS → CALIBRATE`에서 표시되는 다섯 지점을 순서대로 누릅니다. `FIT OK`가 나오면 격자에서 터치 위치를 확인하고 `SAVE`로 저장합니다.

[MQTT 통신](Batch_Uploader_v1_10_9/firmware/ESP32_ERack_240x960/ErackMqtt311.h) · [터치 보정 코드](Batch_Uploader_v1_10_9/firmware/ESP32_ERack_240x960/ErackTouchCalibration.h) · [OTA 처리](Batch_Uploader_v1_10_9/firmware/ESP32_ERack_240x960/ErackOTA.h)

## 3. Windows Controller

`RUN_CONTROLLER.bat`로 실행해 시험용 브로커에 연결합니다. `status`, `sensor`, `display`의 QoS 1 구독 승인(SUBACK)을 확인합니다. **전체 랙 모드 적용**은 현재 브로커의 일반 랙과 이후 등록되는 일반 랙에도 영향을 줍니다. 화면 필터를 바꿔도 다른 랙의 타이머와 제어는 계속됩니다.

| 모드 | 동작 | 주로 쓰는 상황 |
| --- | --- | --- |
| Observe | SYNC로 두 센서 값을 새로 받고 안정화 후 `EMPTY`, `INBOUNDING`, `ERROR` 등을 표시합니다. RFID는 자동 확정하지 않습니다. | 배선과 센서 조합 시험 |
| Manual | 작업자가 선택한 보드의 상태, RFID, 점멸 등을 직접 지정합니다. | 특정 칸의 색상과 물리 위치 확인 |
| Auto | 두 센서가 ON이면 `INBOUNDING`으로 전환하고 설정한 지연 후 시험 RFID로 `INBOUND`를 보냅니다. | 외부 WCS 없이 입고 흐름 재현 |

**센서 오류의 복구 조건** · 한쪽만 ON인 상태가 3초간 유지되면 `SENSOR_MISMATCH`가 발생합니다. 이후 두 센서가 모두 ON이 되어도 오류가 유지됩니다. 두 센서가 모두 OFF로 3초간 안정되면 `EMPTY`로 복귀합니다. [상태 판정 코드](Windows_Controller/wcs_logic.py)에서 이 조건을 확인할 수 있습니다.

### 운영 화면에서 확인할 항목

- **전체 랙 대시보드와 배치도** · 랙별 등록 수, ONLINE/OFFLINE/UNKNOWN, 센서 조합, 표시 상태와 오류 이력을 봅니다. LCD 미리보기는 브로커에서 수신한 마지막 `display` 명령을 보여줍니다. 실제 패널에 그려졌는지는 실물에서 확인합니다.
- **보드 찾기와 위치 교환** · BLINK로 실물 위치를 찾고 MAC을 조회해 교환 대상을 확인합니다. 교환 후 같은 PC와 사용자 계정의 Uploader가 결과를 참고하고, 실제 응답을 재확인해 등록을 갱신합니다.
- **Controller 일괄 OTA** · [순차 배포 코드](Windows_Controller/bulk_firmware.py)는 재부팅과 OFFLINE, 목표 버전의 ONLINE, 대상 MAC까지 대조한 뒤 다음 보드로 넘어갑니다. Uploader에서 버전 적용에 성공했더라도 Controller에서 MAC 확인을 기다리는 상황이 생길 수 있습니다.

| 증상 | 먼저 확인할 내용 |
| --- | --- |
| ONLINE인데 `AWAIT DISPLAY`가 보임 | `display`는 보관되지 않습니다. 연결 후 새 명령을 수신했는지 확인하세요. |
| 보드 교환 후 과거 MAC 불일치 | 기존 브로커에서 실시간 동기화를 실행해 현재 토픽과 실물 MAC을 대조하세요. |
| `REBOOTING`에서 진행이 멈춤 | 새 브로커·주소로 변경했는지와 새 연결의 `fwVersion`을 확인하세요. 다운로드 단계에서 실패했다면 `ota-state`의 `reason`과 시리얼 로그에서 Wi-Fi, DNS, TCP, TLS 중 어느 단계에서 멈췄는지 확인하세요. |

[대시보드](Windows_Controller/rack_dashboard.py) · [배치도](Windows_Controller/rack_map.py) · [오류 이력](Windows_Controller/rack_alerts.py) · [WCS 시뮬레이터](Windows_Controller/wcs_simulator.py)

## 저장소 관리

현장 Wi-Fi 정보는 Batch Uploader에서 입력해 보드의 NVS에 저장하세요. 기존 NVS에 저장된 Wi-Fi 정보는 펌웨어 기본값보다 우선합니다. 처음 실행할 때 Controller와 Monitor에서 브로커 주소와 포트를 확인하세요. PC별 설정과 로그는 `.gitignore`에 포함했습니다. 실제 장비 목록, 비밀번호, 업로드 결과는 로컬에서 관리하세요.
