#pragma once
// WCS MQTT spec (2026-11-24): {"version":"...","url":"https://..."}.
// MQTT response remains {version,state,reason} on /ota-state; status.fwVersion confirms update.
// Backward-compatible input: legacy {version,path,port} and optional PC {host,sha256}.
// Trusted LAN HTTP (PC) and HTTPS (WCS self-signed TLS) both use an absolute URL.
// WCS reports SUCCESS by observing retained status.fwVersion after reboot.
// Existing sensor/display/sync behavior stays outside this header.
#include <Arduino.h>
#include "ErackJson.h"
#include <ctype.h>
#include <WiFi.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Update.h>
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "mbedtls/sha256.h"

#ifndef FW_VERSION
#define FW_VERSION "UNVERSIONED"
#endif

namespace ErackOTA {
  static String otaTopic;
  static String stateTopic;
  static String reqVersion, reqUrl, reqPath, reqHost, reqSha256;
  static String reqERackId, reqLocation;
  static String reqBrokerHost;
  static uint16_t reqBrokerPort=0;
  static bool reqBrokerChange=false;
  static String reqWiFiSsid,reqWiFiPassword;
  static bool reqWiFiChange=false;
  // All three optional moves are staged together; callback never logs the PSK.
  static bool (*wifiWriter)(const String &,const String &,const String &,uint16_t,const String &,const String &)=nullptr;
  static void setWiFiWriter(bool (*fn)(const String &,const String &,const String &,uint16_t,const String &,const String &)) {wifiWriter=fn;}
  static bool (*brokerWriter)(const String &, uint16_t, const String &, const String &)=nullptr;
  static void setBrokerWriter(bool (*writer)(const String &, uint16_t, const String &, const String &)) {brokerWriter=writer;}
  static bool reqIdentityChange=false, reqConfigOnly=false;
  static bool identityCommitted=false;
  static bool (*identityWriter)(const String &,const String &)=nullptr;
  static void setIdentityWriter(bool (*writer)(const String &,const String &)) {identityWriter=writer;}

  static uint16_t reqPort = 0;
  static String failReason;
  static volatile int phase=0;  // 0 idle; 1 queued; 2 downloading; 3 rebooting; -1 failed; 4 skipped
  static bool workerStarted=false;
  static uint32_t bootMs=0, rebootAt=0;
  static bool stateSent=false;
  static bool rebootMessageSent=false;
  static uint16_t rebootMessageId=0;
  static uint32_t rebootWaitStart=0;
  // WCS waits up to 300s for the new version. Give an AP/broker outage time
  // to recover but retain 30s for a rollback before WCS's 5-minute deadline.
  static constexpr uint32_t BOOT_VERIFY_TIMEOUT_MS=270000;
  static bool bootVerificationWarningSent=false;
  static bool bootRollbackFailureLogged=false;

  static bool pendingVerify() {
    esp_ota_img_states_t state;
    return esp_ota_get_state_partition(esp_ota_get_running_partition(), &state)==ESP_OK &&
           state==ESP_OTA_IMG_PENDING_VERIFY;
  }
  static void setIdentity(const String &rack, const String &location) {
    otaTopic="erack/board/"+rack+"/"+location+"/ota";
    stateTopic="erack/board/"+rack+"/"+location+"/ota-state";
  }
  static void setup(const String &rack, const String &location) {
    setIdentity(rack,location);
    bootMs=millis();
    bootVerificationWarningSent=false;
    bootRollbackFailureLogged=false;
    const esp_partition_t *next=esp_ota_get_next_update_partition(nullptr);
    Serial.printf("[WCS OTA] version=%s partition=%s pendingVerify=%u\n", FW_VERSION,
                  next ? next->label : "NOT_AVAILABLE", pendingVerify() ? 1 : 0);
  }
  static String commandTopic() { return otaTopic; }
  static bool readString(const String &s, const char *key, String &out) {
    return ErackJson::readString(s,key,out);
  }
  static bool readPort(const String &s,uint16_t &out) {
    uint32_t n=0;
    if(!ErackJson::Object(s.c_str(),s.length()).unsignedInt("port",n) || !n || n>65535)return false;
    out=(uint16_t)n;return true;
  }
  static bool validPath(const String &s) {
    // Only the known machine-wise file route; prevent arbitrary cross-origin URLs.
    if(!s.startsWith("/api/file/") || s.length()>200 || s.length()<=10)return false;
    if(s.indexOf("..")>=0 || s.indexOf('?')>=0 || s.indexOf('#')>=0 || s.indexOf('\\')>=0)return false;
    for(size_t i=0;i<s.length();++i) {
      const char c=s[i];
      if(!(isalnum((unsigned char)c)||c=='/'||c=='-'||c=='_'||c=='.'))return false;
    }
    return true;
  }
  static bool privateHost(const String &host) {
    IPAddress addr;
    if(!addr.fromString(host))return false;
    const int a=addr[0],b=addr[1];
    return a==10 || (a==172 && b>=16 && b<=31) || (a==192 && b==168);
  }
  static bool validDownloadUrl(const String &url) {
    // WCS supplies an already-complete HTTPS URL. Do not reconstruct host/path.
    // Keep legacy PC HTTP restricted to private IPv4 and /api/file/.
    const bool tls=url.startsWith("https://");
    const bool plain=url.startsWith("http://");
    if((!tls && !plain) || url.length()>1024)return false;
    const int authorityStart=tls ? 8 : 7;
    const int pathAt=url.indexOf('/',authorityStart);
    if(pathAt<=authorityStart)return false;
    const String authority=url.substring(authorityStart,pathAt);
    if(authority.isEmpty() || authority.indexOf('@')>=0 || authority.indexOf('#')>=0 || authority.indexOf('?')>=0)return false;
    const int colon=authority.lastIndexOf(':');
    String host=authority;
    if(colon>=0) {
      host=authority.substring(0,colon);
      const String portStr=authority.substring(colon+1);
      if(portStr.isEmpty() || portStr.length()>5)return false;
      uint32_t port=0;
      for(size_t i=0;i<portStr.length();++i) {
        if(!isdigit((unsigned char)portStr[i]))return false;
        port=port*10+(portStr[i]-'0');
        if(port>65535)return false;
      }
      if(!port)return false;
    }
    if(host.isEmpty() || host.length()>253 || host.indexOf(':')>=0)return false;
    for(size_t i=0;i<host.length();++i) {
      const char c=host[i];
      if(!(isalnum((unsigned char)c)||c=='-'||c=='.'))return false;
    }
    const String path=url.substring(pathAt);
    if(path.isEmpty() || path.indexOf('#')>=0 || path.indexOf('\\')>=0 || path.indexOf("..")>=0)return false;
    for(size_t i=0;i<path.length();++i) {
      const char c=path[i];
      if((unsigned char)c<0x21 || (unsigned char)c>0x7E || c=='"' || c=='<' || c=='>')return false;
    }
    return tls ? true : (privateHost(host) && validPath(path));
  }
  // This is a local, opt-in extension to MQTT-SPEC.md, not a WCS protocol change.
  // Exactly one rack identity must not be applied independently of the other.
  static bool validIdentityComponent(const String &value) {
    if(value.isEmpty() || value.length()>64)return false;
    for(size_t i=0;i<value.length();++i) {
      char c=value[i];
      if(!((c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='-'||c=='_'))return false;
    }
    return true;
  }
  static bool validLocation(const String &loc) {
    return ErackJson::validLocation(loc.c_str(),loc.length());
  }
  static bool boolTrueField(const String &s,const char *field) {
    bool out=false;return ErackJson::Object(s.c_str(),s.length()).boolean(field,out) && out;
  }
  static bool validBroker(const String &host, uint16_t port) {
    // WCS on-device Settings accepts numeric IPv4; remote provisioning matches it.
    IPAddress ip;
    return port>0 && ip.fromString(host) && ip.toString()==host &&
           ip[0]!=0 && ip[0]!=127 && ip[0]<224 && ip[3]!=255;
  }
  static bool readBrokerPort(const String &json, uint16_t &port) {
    uint32_t n=0;
    if(!ErackJson::Object(json.c_str(),json.length()).unsignedInt("brokerPort",n) || !n || n>65535)return false;
    port=(uint16_t)n;return true;
  }
  static bool validWiFi(const String &ssid,const String &password) {
    // ESP32 Wi-Fi API: SSID 1..32 bytes; open AP or WPA password 8..63 bytes.
    if(ssid.isEmpty() || ssid.length()>32)return false;
    for(size_t i=0;i<ssid.length();++i)if((unsigned char)ssid[i]<0x20)return false;
    if(password.isEmpty())return true;
    if(password.length()>=8 && password.length()<=63)return true;
    if(password.length()==64) {
      for(size_t i=0;i<64;i++)if(!isxdigit((unsigned char)password[i]))return false;
      return true;
    }
    return false;
  }
  static bool validSha(const String &sha) {
    if(sha.length()!=64)return false;
    for(size_t i=0;i<64;i++)if(!isxdigit((unsigned char)sha[i]))return false;
    return true;
  }
  static bool handleCommand(const String &topic,const String &msg) {
    if(topic!=otaTopic)return false;
    if(phase!=0)return true; // do not run overlapping OTA/configuration requests
    String version;
    if(!readString(msg,"version",version) || version.isEmpty() || version.length()>32)return true;
    reqVersion=version;
    reqUrl="";reqPath="";reqPort=0;reqHost="";reqSha256="";
    reqERackId="";reqLocation="";reqIdentityChange=false;reqConfigOnly=false;identityCommitted=false;
    reqBrokerHost="";reqBrokerPort=0;reqBrokerChange=false;reqWiFiSsid="";reqWiFiPassword="";reqWiFiChange=false;
    failReason="";stateSent=false;rebootMessageSent=false;rebootAt=0;rebootMessageId=0;rebootWaitStart=0;workerStarted=false;

    const bool hasRack=ErackJson::has(msg,"eRackId");
    const bool hasLoc=ErackJson::has(msg,"locationCode");
    const bool hasConfigOnly=ErackJson::has(msg,"configOnly");
    reqConfigOnly=boolTrueField(msg,"configOnly");
    if(hasRack!=hasLoc || (hasConfigOnly && !reqConfigOnly)) {
      failReason="INVALID_IDENTITY_FIELDS";phase=-1;return true;
    }
    if(hasRack) {
      if(!readString(msg,"eRackId",reqERackId) || !readString(msg,"locationCode",reqLocation) ||
         !validIdentityComponent(reqERackId) || !validLocation(reqLocation)) {
        failReason="INVALID_IDENTITY";phase=-1;return true;
      }
      reqIdentityChange=true;
      if(!identityWriter) {failReason="IDENTITY_UNSUPPORTED";phase=-1;return true;}
    }
    const bool hasBroker=ErackJson::has(msg,"brokerHost");
    const bool hasBrokerPort=ErackJson::has(msg,"brokerPort");
    if(hasBroker!=hasBrokerPort) {
      failReason="INVALID_BROKER_FIELDS";phase=-1;return true;
    }
    if(hasBroker) {
      if(!readString(msg,"brokerHost",reqBrokerHost) ||
         !readBrokerPort(msg,reqBrokerPort) || !validBroker(reqBrokerHost,reqBrokerPort)) {
        failReason="INVALID_BROKER";phase=-1;return true;
      }
      reqBrokerChange=true;
      if(!brokerWriter) {failReason="BROKER_UNSUPPORTED";phase=-1;return true;}
    }
    const bool hasSsid=ErackJson::has(msg,"wifiSsid");
    const bool hasPassword=ErackJson::has(msg,"wifiPassword");
    if(hasSsid!=hasPassword) {failReason="INVALID_WIFI_FIELDS";phase=-1;return true;}
    if(hasSsid) {
      if(!readString(msg,"wifiSsid",reqWiFiSsid) ||
         !readString(msg,"wifiPassword",reqWiFiPassword) ||
         !validWiFi(reqWiFiSsid,reqWiFiPassword)) {
        failReason="INVALID_WIFI";phase=-1;return true;
      }
      reqWiFiChange=true;
      if(!wifiWriter) {failReason="WIFI_UNSUPPORTED";phase=-1;return true;}
    }
    if(reqConfigOnly) {
      // Config-only ignores FW_VERSION ordering; this firmware supports the command.
      // Standard firmware OTA still compares its image version to the running build.
      if((!reqIdentityChange && !reqBrokerChange && !reqWiFiChange) ||
         ErackJson::has(msg,"url") || ErackJson::has(msg,"path") ||
         ErackJson::has(msg,"host") || ErackJson::has(msg,"port") ||
         ErackJson::has(msg,"sha256")) {
        failReason="INVALID_CONFIG_ONLY";phase=-1;return true;
      }
      phase=3; // ACK REBOOTING on the original identity, commit NVS, then restart.
      return true;
    }
    if(version==String(FW_VERSION)) {
      if(reqIdentityChange || reqBrokerChange || reqWiFiChange){failReason="CONFIG_REQUIRES_UPDATE_OR_CONFIG_ONLY";phase=-1;}
      else {phase=4;return true;}
      return true;
    }
    String url,path,host,sha;uint16_t port=0;
    const bool hasUrl=ErackJson::has(msg,"url");
    const bool hasHost=ErackJson::has(msg,"host");
    const bool hasSha=ErackJson::has(msg,"sha256");
    if(hasSha && (!readString(msg,"sha256",sha) || !validSha(sha))) {
      failReason="INVALID_SHA256";phase=-1;return true;
    }
    if(hasUrl) {
      if(hasHost || ErackJson::has(msg,"path") || ErackJson::has(msg,"port") ||
         !readString(msg,"url",url) || !validDownloadUrl(url)) {
        failReason="INVALID_URL";phase=-1;return true;
      }
    } else {
      if(!readString(msg,"path",path) || !readPort(msg,port) || !validPath(path) ||
         (hasHost!=hasSha) ||
         (hasHost && (!readString(msg,"host",host) || !privateHost(host)))) {
        failReason="INVALID_LEGACY_COMMAND";phase=-1;return true;
      }
      if(hasHost)url="http://"+host+":"+String(port)+path;
    }
    reqUrl=url;reqPath=path;reqPort=port;reqHost=host;reqSha256=sha;
    phase=1;
    return true;
  }
  static String safeJsonString(const String &s) {
    std::string raw(s.c_str(),s.length());
    if(raw.size()>120) {raw.resize(120);while(!raw.empty() && !ErackJson::validUtf8(raw))raw.pop_back();}
    if(!ErackJson::validUtf8(raw))raw="Invalid UTF-8 diagnostic";
    return String(ErackJson::escape(raw).c_str());
  }
  static bool sendState(ErackMqtt311 &mqtt,const String &state,const String &reason="",uint16_t *packetId=nullptr) {
    String json=String("{\"version\":\"")+safeJsonString(reqVersion)+"\",\"state\":\""+
           state+"\",\"reason\":\""+safeJsonString(reason)+"\"}";
    return mqtt.publish(stateTopic,json,false,packetId);
  }
  // The WCS 3.6 contract stays {version,state,reason}; for HTTP -1 the
  // FAILED.reason retains "HTTP -1" and appends a short diagnostic stage.
  // These are snapshots taken AFTER the original failed GET, not definitive
  // evidence of the original failure stage. Never output the URL path/token.
  static String diagnoseHttpGetFailure(const String &url, int httpCode,
                                       const String &detail, int firstTlsError,
                                       const String &firstTlsDetail) {
    const bool tls=url.startsWith("https://");
    const int authorityStart=tls ? 8 : 7;
    const int slash=url.indexOf('/',authorityStart);
    if(slash<=authorityStart) {
      Serial.printf("[WCS OTA][HTTP-DIAG] code=%d stage=INVALID_ENDPOINT\n",httpCode);
      return "INVALID_ENDPOINT";
    }
    const String authority=url.substring(authorityStart,slash);
    String host=authority;
    uint16_t port=tls ? 443 : 80;
    const int colon=authority.lastIndexOf(':');
    if(colon>=0) {
      host=authority.substring(0,colon);
      port=(uint16_t)authority.substring(colon+1).toInt();
    }
    const String local=WiFi.localIP().toString();
    const String gateway=WiFi.gatewayIP().toString();
    Serial.printf("[WCS OTA][HTTP-DIAG] original_GET=%d (%s) scheme=%s host=%s port=%u wifi=%d RSSI=%d heap=%u localIP=%s gateway=%s\n",
                  httpCode,detail.c_str(),tls?"HTTPS":"HTTP",host.c_str(),
                  (unsigned int)port,(int)WiFi.status(),WiFi.RSSI(),
                  (unsigned int)ESP.getFreeHeap(),local.c_str(),gateway.c_str());
    // First-hand TLS error information was captured IMMEDIATELY after GET.
    if(tls) {
      Serial.printf("[WCS OTA][HTTP-DIAG] original_TLS_error=%d message=%s\n",
                    firstTlsError,firstTlsDetail.isEmpty()?"(not reported)":firstTlsDetail.c_str());
    }
    if(httpCode>=0) {
      Serial.println("[WCS OTA][HTTP-DIAG] result=HTTP_RESPONSE (not a transport error)");
      return "HTTP_RESPONSE";
    }
    if(WiFi.status()!=WL_CONNECTED) {
      Serial.println("[WCS OTA][HTTP-DIAG] stage=WIFI_DISCONNECTED; reconnect to AP before retry");
      return "WIFI_DISCONNECTED";
    }
    IPAddress address;
    if(!address.fromString(host) && WiFi.hostByName(host.c_str(),address)!=1) {
      Serial.printf("[WCS OTA][HTTP-DIAG] stage=DNS_PROBE_FAILED host=%s\n",host.c_str());
      return "DNS_PROBE_FAILED";
    }
    Serial.printf("[WCS OTA][HTTP-DIAG] DNS_PROBE_OK ip=%s\n",address.toString().c_str());

    // Raw TCP to separate network/firewall issues from TLS/HTTP issues.
    // A second connection does not reuse HTTPClient's failed connection.
    WiFiClient tcpProbe;
    const uint32_t tcpStarted=millis();
    const bool tcpOk=tcpProbe.connect(address,port,4000);
    tcpProbe.stop();
    Serial.printf("[WCS OTA][HTTP-DIAG] TCP_PROBE_%s elapsed=%lums\n",
                  tcpOk?"OK":"FAILED",(unsigned long)(millis()-tcpStarted));
    if(!tcpOk) {
      Serial.printf("[WCS OTA][HTTP-DIAG] stage=TCP_PROBE_FAILED; check ESP32 subnet/router/firewall and %s:%u\n",
                    host.c_str(),(unsigned int)port);
      return "TCP_PROBE_FAILED";
    }
    if(!tls) {
      Serial.println("[WCS OTA][HTTP-DIAG] stage=HTTPCLIENT_OR_TRANSIENT; TCP probe OK after GET failure");
      return "HTTPCLIENT_OR_TRANSIENT";
    }

    // TLS probe uses the same insecure-certificate rule as WCS and the
    // ORIGINAL hostname (SNI). It does NOT request/download the OTA file.
    // Only run after failure; success here is NOT proof the first GET worked.
    if(ESP.getFreeHeap()<45000) {
      Serial.println("[WCS OTA][HTTP-DIAG] stage=TLS_PROBE_SKIPPED_LOW_HEAP; no spare heap for safe TLS diagnostic");
      return "TLS_PROBE_SKIPPED_LOW_HEAP";
    }
    WiFiClientSecure tlsProbe;
    tlsProbe.setInsecure();
    tlsProbe.setTimeout(8);
    tlsProbe.setHandshakeTimeout(8);
    const uint32_t tlsStarted=millis();
    const bool tlsOk=tlsProbe.connect(host.c_str(),port);
    char tlsMessage[128]={0};
    const int tlsProbeError=tlsProbe.lastError(tlsMessage,sizeof(tlsMessage));
    tlsProbe.stop();
    Serial.printf("[WCS OTA][HTTP-DIAG] TLS_PROBE_%s elapsed=%lums error=%d message=%s\n",
                  tlsOk?"OK":"FAILED",(unsigned long)(millis()-tlsStarted),tlsProbeError,
                  tlsMessage[0]?tlsMessage:"(not reported)");
    if(!tlsOk) {
      Serial.println("[WCS OTA][HTTP-DIAG] stage=TLS_PROBE_FAILED; inspect TLS version/ciphers/memory/server configuration");
      return "TLS_PROBE_FAILED";
    }
    Serial.println("[WCS OTA][HTTP-DIAG] stage=HTTPS_GET_TRANSIENT; DNS/TCP/TLS probes succeeded AFTER original GET failed");
    return "HTTPS_GET_TRANSIENT";
  }
  static void worker(void *) {
    const String url=reqUrl;
    bool done=false,started=false;
    String error;
    WiFiClient plainClient;
    WiFiClientSecure secureClient;
    HTTPClient http;
    mbedtls_sha256_context shaContext;
    bool shaStarted=false;
    mbedtls_sha256_init(&shaContext);
    do {
      const esp_partition_t *partition=esp_ota_get_next_update_partition(nullptr);
      if(!partition){error="NO_OTA_PARTITION";break;}
      http.setTimeout(12000);
      http.setFollowRedirects(HTTPC_DISABLE_FOLLOW_REDIRECTS);
      if(url.startsWith("https://")) {
        // WCS/MW uses its own self-signed certificate (explicit contract).
        // This disables server identity validation: use only on trusted LAN.
        secureClient.setInsecure();
        secureClient.setTimeout(12);
        if(!http.begin(secureClient,url)){error="HTTPS_BEGIN_FAILED";break;}
      } else if(url.startsWith("http://")) {
        if(!http.begin(plainClient,url)){error="HTTP_BEGIN_FAILED";break;}
      } else {error="UNSUPPORTED_URL_SCHEME";break;}
      const uint32_t getStarted=millis();
      const int code=http.GET();
      if(code!=HTTP_CODE_OK) {
        // Read the ORIGINAL request's TLS error before any secondary probe.
        // HTTPClient's -1 alone does not distinguish TCP from TLS failure.
        char originalTlsMessage[128]={0};
        int originalTlsError=0;
        if(url.startsWith("https://"))
          originalTlsError=secureClient.lastError(originalTlsMessage,sizeof(originalTlsMessage));
        Serial.printf("[WCS OTA][HTTP-DIAG] GET duration=%lums\n",
                      (unsigned long)(millis()-getStarted));
        error="HTTP "+String(code);
        const String originalHttpError=http.errorToString(code);
        // Free the original TLS/HTTP connection before allocating a second
        // TLS context for diagnostics. The first-hand TLS error was saved.
        http.end();
        const String stage=diagnoseHttpGetFailure(url,code,originalHttpError,
                                                  originalTlsError,String(originalTlsMessage));
        // The WCS reason remains a single text field, without changing
        // any state enum; old viewers still see the leading "HTTP -1".
        if(code==-1) {
          error += " [";
          error += stage;
          error += "]";
          if(originalTlsError!=0) {
            error += " TLS=";
            error += String(originalTlsError);
          }
        }
        Serial.printf("[WCS OTA][HTTP-DIAG] FAILED reason=%s (post-GET probe is indicative only)\n",
                      error.c_str());
        break;
      }
      const int n=http.getSize();
      if(n<=0 || (size_t)n>partition->size){error="INVALID_IMAGE_SIZE";break;}
      if(!Update.begin((size_t)n,U_FLASH)){error="UPDATE_BEGIN_FAILED";break;}
      started=true;
      if(reqSha256.length()) {
        if(mbedtls_sha256_starts(&shaContext,0)!=0){error="SHA256_START_FAILED";break;}
        shaStarted=true;
      }
      Stream *stream=http.getStreamPtr();
      uint8_t buf[2048];size_t total=0;uint32_t lastData=millis();
      while(total<(size_t)n) {
        if(WiFi.status()!=WL_CONNECTED){error="WIFI_DISCONNECTED";break;}
        int avail=stream->available();
        if(avail<=0) {
          if(millis()-lastData>15000){error="HTTP_TIMEOUT";break;}
          vTaskDelay(1);continue;
        }
        size_t take=min((size_t)avail,min(sizeof(buf),(size_t)n-total));
        int got=stream->readBytes(buf,take);
        if(got<=0)continue;
        lastData=millis();
        if(shaStarted && mbedtls_sha256_update(&shaContext,buf,(size_t)got)!=0) {
          error="SHA256_UPDATE_FAILED";break;
        }
        if(Update.write(buf,(size_t)got)!=(size_t)got){error="FLASH_WRITE_FAILED";break;}
        total+=(size_t)got;
      }
      if(error.length())break;
      if(shaStarted) {
        uint8_t hash[32]={};
        if(mbedtls_sha256_finish(&shaContext,hash)!=0){error="SHA256_FINISH_FAILED";break;}
        const char hex[]="0123456789abcdef";
        String digest;digest.reserve(64);
        for(unsigned int i=0;i<32;++i){digest+=hex[hash[i]>>4];digest+=hex[hash[i]&0xF];}
        if(!digest.equalsIgnoreCase(reqSha256)){error="SHA256_MISMATCH";break;}
      }
      if(!Update.end()){error="IMAGE_VERIFY_FAILED";break;}
      started=false;
      done=true;
    } while(false);
    if(!done && started)Update.abort();
    mbedtls_sha256_free(&shaContext);
    http.end();
    failReason=error;
    phase=done ? 3 : -1;
    vTaskDelete(nullptr);
  }
  static void confirmIfWcsConnected(ErackMqtt311 &mqtt);
  static void poll(ErackMqtt311 &mqtt) {
    // Do not mark OTA image valid until the broker has PUBACKed the retained
    // online status with the running FW_VERSION (not just after TCP CONNECT).
    confirmIfWcsConnected(mqtt);
    if(pendingVerify()) {
      const uint32_t elapsed=(uint32_t)(millis()-bootMs);
      if(elapsed>=120000 && !bootVerificationWarningSent) {
        bootVerificationWarningSent=true;
        Serial.printf("[WCS OTA] image pending; MQTT ONLINE PUBACK not seen after %lus; retrying until %lus\n",
                      (unsigned long)(elapsed/1000),(unsigned long)(BOOT_VERIFY_TIMEOUT_MS/1000));
      }
      if(elapsed>=BOOT_VERIFY_TIMEOUT_MS && !bootRollbackFailureLogged) {
        Serial.println("[WCS OTA] post-boot MQTT confirmation timeout (270s), rollback requested");
        esp_err_t rollback=esp_ota_mark_app_invalid_rollback_and_reboot();
        if(rollback!=ESP_OK) {
          bootRollbackFailureLogged=true;
          Serial.printf("[WCS OTA] rollback FAILED: %s; keeping diagnostics alive\n",esp_err_to_name(rollback));
        }
      }
    }
    if(phase==4 && !stateSent && mqtt.connected()) {
      if(sendState(mqtt,"SKIPPED")){stateSent=true;phase=0;}
    }
    if(phase==1 && !workerStarted && mqtt.connected()) {
      if(reqUrl.isEmpty()) {
        // Only legacy WCS messages need the connected broker IP.
        if(reqHost.isEmpty())reqHost=mqtt.brokerIP();
        if(reqHost.isEmpty() || reqHost=="0.0.0.0") {
          failReason="NO_BROKER_IP";phase=-1;
        } else {
          reqUrl="http://"+reqHost+":"+String(reqPort)+reqPath;
          if(!validDownloadUrl(reqUrl)){failReason="INVALID_LEGACY_URL";phase=-1;}
        }
      }
      if(phase==1 && sendState(mqtt,"DOWNLOADING")) {
        workerStarted=true;phase=2;
        // Remote download runs outside MQTT callback and Arduino loop task.
        if(xTaskCreatePinnedToCore(worker,"wcs_ota",16384,nullptr,1,nullptr,0)!=pdPASS) {
          failReason="NO_WORKER_TASK";phase=-1;
        }
      }
    }
    if(phase==-1 && !stateSent && mqtt.connected()) {
      if(sendState(mqtt,"FAILED",failReason)){stateSent=true;phase=0;}
    }
    if(phase==3) {
      if(!rebootWaitStart)rebootWaitStart=millis();
      if(!rebootMessageSent && mqtt.connected()) {
        uint16_t packetId=0;
        if(sendState(mqtt,"REBOOTING","",&packetId)) {
          rebootMessageSent=true;
          rebootMessageId=packetId;
        }
      }
      if(rebootMessageSent && !mqtt.connected()) {
        // Lost connection while PUBACK was pending; resend on a new session.
        rebootMessageSent=false;
        rebootMessageId=0;
        Serial.println("[WCS OTA] connection lost before REBOOTING PUBACK; waiting for MQTT retry");
      }
      if(rebootMessageSent && mqtt.connected() &&
         mqtt.publicationAcknowledged(rebootMessageId) && !rebootAt) {
        Serial.println("[WCS OTA] REBOOTING PUBACK confirmed");
        rebootAt=millis()+300; // allow serial/MQTT processing to settle
      }
      if(rebootAt && (int32_t)(millis()-rebootAt)>=0) {
        if((reqIdentityChange || reqBrokerChange || reqWiFiChange) && !identityCommitted) {
          // Persist only after REBOOTING PUBACK on the ORIGINAL broker/topic.
          // Broker migration is staged with a recovery record in NVS.
          // If NVS cannot be verified, do not silently move the device.
          const bool saved=reqWiFiChange
              ? (wifiWriter && wifiWriter(reqWiFiSsid,reqWiFiPassword,reqBrokerHost,reqBrokerPort,reqERackId,reqLocation))
              : (reqBrokerChange
                  ? (brokerWriter && brokerWriter(reqBrokerHost,reqBrokerPort,reqERackId,reqLocation))
                  : (identityWriter && identityWriter(reqERackId,reqLocation)));
          if(!saved) {
            Serial.println("[WCS OTA] CONFIG_SAVE_FAILED; keeping old settings");
            if(mqtt.connected())sendState(mqtt,"FAILED","CONFIG_SAVE_FAILED");
            if(reqConfigOnly){phase=0;return;}
          } else {
            identityCommitted=true;
            Serial.printf("[WCS OTA] configuration staged; wifiChange=%u brokerChange=%u idChange=%u; rebooting\n",
                          reqWiFiChange?1:0,reqBrokerChange?1:0,reqIdentityChange?1:0);
          }
        }
        if(mqtt.connected())mqtt.disconnectGracefully(850); // old retained status becomes offline
        ESP.restart();
      }
      // Never silently boot a flashed image when WCS has NOT acknowledged
      // REBOOTING. Restore the running partition so a later power cycle does
      // not unexpectedly activate a version WCS already deemed FAILED.
      if((uint32_t)(millis()-rebootWaitStart)>60000) {
        if(reqConfigOnly) {
          failReason="REBOOT_ACK_TIMEOUT";stateSent=false;phase=-1;
          Serial.println("[WCS OTA] config-only cancelled: no REBOOTING PUBACK");
        } else {
          esp_err_t restore=esp_ota_set_boot_partition(esp_ota_get_running_partition());
          if(restore==ESP_OK) {
            Serial.println("[WCS OTA] REBOOTING PUBACK timeout; old boot partition restored, keeping running FW");
            failReason="REBOOT_ACK_TIMEOUT";stateSent=false;phase=-1;
          } else {
            // Still run the old firmware in this session; do not force restart.
            Serial.printf("[WCS OTA] CRITICAL boot partition restore failed: %s\n",esp_err_to_name(restore));
            failReason="BOOT_PARTITION_RESTORE_FAILED";stateSent=false;phase=-1;
          }
        }
      }
    }
  }
  static void confirmIfWcsConnected(ErackMqtt311 &mqtt) {
    // connect() has already published retained {status:online,fwVersion}.
    if(mqtt.connected() && mqtt.onlineConfirmed() && pendingVerify()) {
      esp_err_t err=esp_ota_mark_app_valid_cancel_rollback();
      Serial.printf("[WCS OTA] post-MQTT image confirmed (ONLINE PUBACK): %s\n",esp_err_to_name(err));
    }
  }
}
