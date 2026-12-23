"""WCS OTA contract instrumentation in a copied Arduino sketch.
Original .ino and .h remain untouched. Aborts on unfamiliar source layout.
"""
from __future__ import annotations
from pathlib import Path
import re

REPLACEMENTS = [
    ('  if (rackUiMode!=RACK_UI_WCS) return;\n  if (topic==rackWcsTopicSync)',
     '  if (rackUiMode!=RACK_UI_WCS) return;\n  if (ErackOTA::handleCommand(topic,msg)) return;\n  if (topic==rackWcsTopicSync)'),
    ('rackWcsTopicStatus,rackWcsTopicDisplay,rackWcsTopicSync);',
     'rackWcsTopicStatus,rackWcsTopicDisplay,rackWcsTopicSync,ErackOTA::commandTopic());'),
    ('  rackLoadWiFiCredentials();\n  Serial.print("[WiFi] configured SSID:',
     '  rackLoadWiFiCredentials();\n  ErackOTA::setup(rackWcsERackId,rackWcsLocation);\n  Serial.print("[WiFi] configured SSID:'),
    ('  rackServiceNetwork();\n\n  if (rackUiMode==RACK_UI_WCS',
     '  rackServiceNetwork();\n  if (rackUiMode==RACK_UI_WCS) ErackOTA::poll(rackWcsMqtt);\n\n  if (rackUiMode==RACK_UI_WCS'),
]
CONFIRM_ANCHOR='      Serial.println("[WCS] connected / subscriptions and online QoS1 retain sent");'


def normalize_version(version: str) -> str:
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.]+)?',version):
        raise ValueError('펌웨어 버전은 1.9.0 또는 1.9.1 같은 형식으로 입력하세요.')
    if len(version)>32:raise ValueError('버전 문자열이 너무 깁니다.')
    return version


def add_ota_to_sketch(code: str, version: str='1.9.0') -> tuple[str,bool]:
    version=normalize_version(version)
    if 'rackWcsERackId' not in code or '#include "ErackMqtt311.h"' not in code:
        raise RuntimeError('선택한 소스가 지원하는 E-Rack WCS 스케치가 아닙니다.')
    previous=code
    if '#include "ErackOTA.h"' not in code:
        code=code.replace('#include "ErackMqtt311.h"', '#include "ErackMqtt311.h"\n#include "ErackOTA.h"',1)
        for before,after in REPLACEMENTS:
            if code.count(before)!=1:
                raise RuntimeError('안전하게 OTA를 삽입할 수 없는 선택 INO 구조: '+before[:65])
            code=code.replace(before,after,1)
    else:
        required=('ErackOTA::poll(rackWcsMqtt)','ErackOTA::handleCommand(topic,msg)',
                  'ErackOTA::commandTopic()')
        if any(x not in code for x in required):
            raise RuntimeError('선택한 INO의 기존 OTA 코드가 불완전합니다. 정확한 원본 스케치를 지정하세요.')
        code=code.replace('ErackOTA::setup();','ErackOTA::setup(rackWcsERackId,rackWcsLocation);')
        code=code.replace('ErackOTA::setup(rackWcsRackId,rackWcsLocation);','ErackOTA::setup(rackWcsERackId,rackWcsLocation);')
    if CONFIRM_ANCHOR not in code:raise RuntimeError('WCS MQTT 접속 확인 코드를 찾지 못했습니다.')
    if 'ErackOTA::confirmIfWcsConnected(rackWcsMqtt)' not in code:
        code=code.replace(CONFIRM_ANCHOR,'      ErackOTA::confirmIfWcsConnected(rackWcsMqtt);\n'+CONFIRM_ANCHOR,1)
    # Version from GUI is the one truly compiled. It must be visible in MQTT header.
    code=re.sub(r'^\s*#define FW_VERSION\s+"[^"\n]*"\s*\n','',code,flags=re.M)
    code=code.replace('#include "ErackMqtt311.h"',f'#define FW_VERSION "{version}"\n#include "ErackMqtt311.h"',1)
    if 'verifyRollbackLater(void)' not in code:
        code=code.replace('#include "ErackOTA.h"',
          '#include "ErackOTA.h"\nextern "C" bool verifyRollbackLater(void) { return true; }',1)
    return code, code!=previous


def patch_mqtt_header(code: str) -> str:
    old='const String &statusTopic, const String &displayTopic, const String &syncTopic) {'
    if 'const String &otaTopic=String("")' not in code:
        if code.count(old)!=1:raise RuntimeError('MQTT 헤더 연결 함수 형식이 예상과 다릅니다.')
        code=code.replace(old,'const String &statusTopic, const String &displayTopic, const String &syncTopic, const String &otaTopic=String("")) {',1)
        sub='if (!subscribe(displayTopic) || !subscribe(syncTopic) ||\n'
        if code.count(sub)!=1:raise RuntimeError('MQTT 구독 코드 형식이 예상과 다릅니다.')
        code=code.replace(sub,sub+'        (otaTopic.length() && !subscribe(otaTopic)) ||\n',1)
    elif '(otaTopic.length() && !subscribe(otaTopic))' not in code:
        raise RuntimeError('MQTT ota 구독이 누락된 헤더입니다.')
    if 'String brokerIP()' not in code:
        stop='  void stop() { socket_.stop(); isConnected_ = false; used_ = 0; clearPending(); }'
        if stop not in code:raise RuntimeError('MQTT 통신 객체의 stop()을 찾지 못했습니다.')
        code=code.replace(stop,stop+'\n  String brokerIP() { return connected() ? socket_.remoteIP().toString() : String(""); }',1)
    old_payload='!publish(statusTopic,String("{\\"status\\":\\"online\\"}"),true)'
    new_payload='!publish(statusTopic,String("{\\"status\\":\\"online\\",\\"fwVersion\\":\\"")+FW_VERSION+"\\"}",true)'
    if old_payload in code:code=code.replace(old_payload,new_payload,1)
    if 'fwVersion' not in code:raise RuntimeError('MQTT status.fwVersion 삽입 실패')
    return code


def stage_ota_headers(sketch_dir: Path, package_dir: Path):
    sketch_dir=Path(sketch_dir)
    pkg=Path(package_dir)/'firmware'/'ESP32_ERack_240x960'
    hdr=sketch_dir/'ErackMqtt311.h'
    # WCS OTA contract is implemented together with the matching QoS1 MQTT
    # transport. Always stage the package's tested header into the *temporary*
    # sketch folder so an older ErackMqtt311.h beside the selected INO cannot
    # silently restore old subscriptions/status behavior. Original is untouched.
    hdr.write_bytes((pkg/'ErackMqtt311.h').read_bytes())
    hdr.write_text(patch_mqtt_header(hdr.read_text(encoding='utf-8-sig')),encoding='utf-8')
    target=sketch_dir/'ErackOTA.h'
    # Only staging copy: the integration must use the document's contract,
    # not v1.6's incompatible private admin topics.
    target.write_bytes((pkg/'ErackOTA.h').read_bytes())
    (sketch_dir/'ErackJson.h').write_bytes((pkg/'ErackJson.h').read_bytes())
