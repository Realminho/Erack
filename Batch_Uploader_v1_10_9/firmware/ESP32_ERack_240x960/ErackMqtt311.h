#pragma once
#include <Arduino.h>
#include <WiFiClient.h>

// Small MQTT 3.1.1 transport for WCS mode. PubSubClient's publish() is QoS 0,
// therefore it cannot be used for the contract requiring QoS 1 publishes.
// This client implements CONNECT/LWT, SUBSCRIBE, PUBLISH/PUBACK and PINGREQ.
// Only the WCS mode uses it. Legacy QTY/SENSOR retains PubSubClient.
// Online retained status includes fwVersion; LWT retained offline is unchanged.
// Subscriptions: display/sync/ota (all QoS1) on every MQTT reconnect.
class ErackMqtt311 {
public:
  using MessageCallback = void (*)(const String &, const String &);
  void setCallback(MessageCallback cb) { callback_ = cb; }
  bool connected() { return isConnected_ && socket_.connected(); }
  void stop() { socket_.stop(); isConnected_ = false; used_ = 0; clearPending(); resetSubscriptions(); clearDeferred(); deferCallbacks_=false; closing_=false; onlineMessageId_=0; onlineConfirmed_=false; statusTopic_=""; }
  bool onlineConfirmed() const { return onlineConfirmed_; }
  const String &lastError() const { return lastError_; }
  // True only after QoS1 PUBACK has removed a known outbound packet.
  bool publicationAcknowledged(uint16_t id) const { return id != 0 && !isInflight(id); }
  // MQTT 3.1.1: graceful DISCONNECT does NOT trigger the broker LWT.
  // Explicitly publish offline retained/QoS1 and wait briefly for PUBACK.
  bool disconnectGracefully(uint32_t ackTimeoutMs=850) {
    if (!connected()) { stop(); return false; }
    // Do not apply old-session commands during an intentional disconnect.
    closing_=true;
    clearDeferred();
    uint16_t offlineId=0;
    const bool sent=publish(statusTopic_, "{\"status\":\"offline\"}", true, &offlineId);
    bool acked=false;
    if (sent) {
      const uint32_t start=millis();
      while (connected() && millis()-start<ackTimeoutMs) {
        loop();
        acked=connected() && !isInflight(offlineId);
        if (acked) break;
        delay(5);
      }
    }
    if (!acked || !connected()) {
      // If the offline publish was not acknowledged, do NOT send a clean
      // DISCONNECT: an unexpected socket close leaves the broker LWT available.
      stop();
      return false;
    }
    sendPacket(0xE0,nullptr,0); // MQTT DISCONNECT after offline PUBACK
    socket_.flush();
    stop();
    return true;
  }
  String brokerIP() { return connected() ? socket_.remoteIP().toString() : String(""); }

  bool connect(const String &host, uint16_t port, const String &clientId,
               const String &statusTopic, const String &displayTopic, const String &syncTopic, const String &otaTopic=String(""), bool deferApplicationCallbacks=false) {
    stop();
    lastError_="";
    // connect() runs on the network worker. No application callback may run
    // until the Arduino loop has initialized its new-session state.
    deferCallbacks_=deferApplicationCallbacks;
    statusTopic_=statusTopic;
    socket_.setTimeout(2);
    if (!socket_.connect(host.c_str(), port, 2500)) {
      lastError_="TCP_CONNECT_FAILED";
      return false;
    }
    uint8_t body[512]; size_t n=0;
    // Protocol name and MQTT 3.1.1 level.
    appendString(body,n,sizeof(body),String("MQTT"));
    body[n++]=4;
    body[n++]=0x2E; // clean session, will QoS1 + retain, no credentials
    body[n++]=(uint8_t)(KEEPALIVE_SECONDS>>8); body[n++]=(uint8_t)KEEPALIVE_SECONDS; // broker silence limit: 1.5 x 10s
    if (!appendString(body,n,sizeof(body),clientId) ||
        !appendString(body,n,sizeof(body),statusTopic) ||
        !appendString(body,n,sizeof(body),String("{\"status\":\"offline\"}")) ||
        !sendPacket(0x10,body,n)) { stop(); return false; }
    // CONNACK should be 20 02 00 00. Wait only inside network worker task.
    uint8_t ack[4]={};
    if (!readExact(ack,4,2500)) { lastError_="CONNACK_TIMEOUT";stop();return false; }
    if (ack[0]!=0x20 || ack[1]!=0x02 || ack[2]!=0) { lastError_="MALFORMED_CONNACK";stop();return false; }
    if (ack[3]!=0) { lastError_="CONNACK_RC_"+String((int)ack[3]);stop();return false; }
    isConnected_ = true;
    lastRx_ = millis(); lastTx_ = lastRx_;
    // N-07/N-08: SUBSCRIBE sending is not proof of successful subscription.
    // Require every SUBACK to grant QoS1 BEFORE advertising retained ONLINE.
    if (!subscribe(displayTopic) || !subscribe(syncTopic) ||
        (otaTopic.length() && !subscribe(otaTopic))) {
      lastError_="SUBSCRIBE_SEND_FAILED";
      stop(); return false;
    }
    const uint32_t subStart=millis();
    while(connected() && !subscriptionsDenied_ &&
          subscriptionsAccepted_ < subscriptionsExpected_ &&
          (uint32_t)(millis()-subStart)<6500) {
      loop();
      delay(3);
    }
    if(!connected() || subscriptionsDenied_ || subscriptionsAccepted_!=subscriptionsExpected_) {
      if (!(lastError_=="CONNECT_COMMAND_QUEUE_FULL")) lastError_=subscriptionsDenied_ ? "SUBACK_QOS1_REJECTED" :
                 (!connected() ? "SUBACK_CONNECTION_LOST" : "SUBACK_TIMEOUT");
      Serial.printf("[WCS MQTT] subscription failed: %s (%u/%u)\n",lastError_.c_str(),
                    (unsigned)subscriptionsAccepted_,(unsigned)subscriptionsExpected_);
      stop(); return false;
    }
    Serial.printf("[WCS MQTT] SUBACK QoS1 confirmed %u/%u\n",
                  (unsigned)subscriptionsAccepted_,(unsigned)subscriptionsExpected_);
    if(!publish(statusTopic,String("{\"status\":\"online\",\"fwVersion\":\"")+FW_VERSION+"\"}",true,&onlineMessageId_)) {
      lastError_="ONLINE_PUBLISH_FAILED";
      stop(); return false;
    }
    return true;
  }

  // Call from the Arduino loop only, after setting rackMqttOnline and
  // clearing the previous session's display. ACK deferred QoS1 commands
  // only after dispatch, never while the connect worker owns the socket.
  void resumeCallbacks() {
    if (!connected() || closing_) return;
    deferCallbacks_=false;
    while (deferredCount_ && connected()) {
      Deferred item=deferred_[0];
      for (uint8_t i=1;i<deferredCount_;++i) deferred_[i-1]=deferred_[i];
      --deferredCount_;
      deferred_[deferredCount_]=Deferred();
      dispatch(item.topic,item.payload,item.qos,item.id);
    }
  }

  bool publish(const String &topic, const String &json, bool retain=false, uint16_t *publishedId=nullptr) {
    if (!connected() || json.length()>512 || topic.length()>220) return false;
    int slot=-1;
    for (int i=0;i<MAX_INFLIGHT;++i) if (!pending_[i].used) { slot=i; break; }
    if (slot<0) return false;
    uint16_t id=nextPacketId();
    uint8_t body[768];size_t n=0;
    if (!appendString(body,n,sizeof(body),topic) || n+2+json.length()>sizeof(body)) return false;
    body[n++]=(uint8_t)(id>>8); body[n++]=(uint8_t)id;
    memcpy(body+n,json.c_str(),json.length()); n+=json.length();
    Pending &p=pending_[slot];p.used=true;p.id=id;p.packetHeader=(uint8_t)(0x32|(retain?1:0));p.length=n;
    memcpy(p.body,body,n);p.sentAt=millis();
    if (!sendPacket(p.packetHeader,p.body,p.length)) { p.used=false;stop();return false; }
    if (publishedId) *publishedId=id;
    return true;
  }

  void loop() {
    if (!connected()) { if (isConnected_) stop(); return; }
    const uint32_t now=millis();
    if (awaitPing_ && now-lastPing_>=PING_RESPONSE_MS) {
      lastError_="PINGRESP_TIMEOUT";
      Serial.printf("[WCS MQTT] Broker PINGRESP timeout; reconnect required\n");
      stop();return;
    }
    if (!awaitPing_ && (now-lastTx_>=PING_IDLE_MS || now-lastRx_>=PING_IDLE_MS)) {
      if (!sendPacket(0xC0,nullptr,0)) { stop();return; }
      awaitPing_=true;lastPing_=now;
    }
    for (int i=0;i<MAX_INFLIGHT;++i) if (pending_[i].used && now-pending_[i].sentAt>4000) {
      // retransmit as DUP with the SAME packet identifier until PUBACK.
      if (!sendPacket((uint8_t)(pending_[i].packetHeader|0x08),pending_[i].body,pending_[i].length)) {
        stop();return;
      }
      pending_[i].sentAt=now;
    }
    while (socket_.available()>0 && used_<sizeof(rx_)) {
      int c=socket_.read();if (c<0) break; rx_[used_++]=(uint8_t)c;lastRx_=now;
    }
    if (used_==sizeof(rx_)) {stop();return;}
    while (used_>=2) {
      uint32_t len=0,mult=1;size_t index=1;bool complete=false;
      for (;index<used_ && index<=4;++index) {
        uint8_t c=rx_[index];len+=(c&0x7F)*mult;
        if (!(c&0x80)) {complete=true;++index;break;}
        mult*=128;
      }
      if (!complete) {if (index>=5) stop();return;}
      if (len>sizeof(rx_) || index+len>sizeof(rx_)) {stop();return;}
      if (used_<index+len) return;
      const size_t total=index+len;
      onPacket(rx_[0],rx_+index,len);
      // A sync callback may publish two QoS1 sensor snapshots. If a publish
      // detects a broken connection, stop() resets used_ to zero. Never
      // subtract the old packet size from that cleared receive buffer.
      if (!connected() || used_<total) return;
      if (total<used_) memmove(rx_,rx_+total,used_-total);
      used_-=total;
    }
  }
private:
  static constexpr uint16_t KEEPALIVE_SECONDS=10;
  static constexpr uint32_t PING_IDLE_MS=5000;
  static constexpr uint32_t PING_RESPONSE_MS=5000;
  static const int MAX_INFLIGHT=6;
  static const int MAX_SUBSCRIPTIONS=3;
  static const uint8_t MAX_DEFERRED=8;
  struct Deferred { String topic, payload; uint8_t qos=0; uint16_t id=0; };
  Deferred deferred_[MAX_DEFERRED];
  uint8_t deferredCount_=0;
  bool deferCallbacks_=false, closing_=false;
  void clearDeferred() {
    while (deferredCount_) deferred_[--deferredCount_]=Deferred();
  }
  void dispatch(const String &topic,const String &payload,uint8_t qos,uint16_t id) {
    if (callback_) callback_(topic,payload);
    if (qos==1 && connected()) {
      uint8_t ack[2]={(uint8_t)(id>>8),(uint8_t)id};
      if (!sendPacket(0x40,ack,2)) stop();
    }
  }
  struct Pending { bool used=false;uint16_t id=0;uint8_t packetHeader=0;uint16_t length=0;uint32_t sentAt=0;uint8_t body[768]; };
  WiFiClient socket_;
  MessageCallback callback_=nullptr;
  bool isConnected_=false,awaitPing_=false;
  bool onlineConfirmed_=false;
  uint16_t onlineMessageId_=0;
  String statusTopic_;
  String lastError_;
  uint16_t subscriptionIds_[MAX_SUBSCRIPTIONS]={0,0,0};
  uint8_t subscriptionsExpected_=0,subscriptionsAccepted_=0;
  bool subscriptionsDenied_=false;
  uint16_t packetCounter_=0;
  uint32_t lastRx_=0,lastTx_=0,lastPing_=0;
  uint8_t rx_[2048]; size_t used_=0;
  Pending pending_[MAX_INFLIGHT];

  void clearPending() {for (int i=0;i<MAX_INFLIGHT;++i) pending_[i].used=false;awaitPing_=false;}
  void resetSubscriptions() {
    for(int i=0;i<MAX_SUBSCRIPTIONS;++i)subscriptionIds_[i]=0;
    subscriptionsExpected_=subscriptionsAccepted_=0;
    subscriptionsDenied_=false;
  }
  bool isInflight(uint16_t id) const { for (int i=0;i<MAX_INFLIGHT;++i) if (pending_[i].used && pending_[i].id==id)return true; return false; }
  uint16_t nextPacketId() {if (++packetCounter_==0) ++packetCounter_;return packetCounter_;}
  static bool appendString(uint8_t *b,size_t &n,size_t capacity,const String &s) {
    size_t len=s.length();if (len>65535 || n+2+len>capacity) return false;
    b[n++]=(uint8_t)(len>>8);b[n++]=(uint8_t)len;
    memcpy(b+n,s.c_str(),len);n+=len;return true;
  }
  bool sendPacket(uint8_t header,const uint8_t *body,size_t n) {
    if (!socket_.connected()) return false;
    uint8_t prefix[5];size_t p=0;prefix[p++]=header;
    uint32_t v=n;do {uint8_t part=v%128;v/=128;if (v)part|=0x80;prefix[p++]=part;} while (v && p<sizeof(prefix));
    if (socket_.write(prefix,p)!=p) return false;
    if (n && socket_.write(body,n)!=n) return false;
    lastTx_=millis();return true;
  }
  bool readExact(uint8_t *buf,size_t n,uint32_t timeoutMs) {
    uint32_t start=millis();size_t got=0;
    while (got<n && millis()-start<timeoutMs) {
      if (socket_.available()) {int c=socket_.read();if (c>=0)buf[got++]=(uint8_t)c;}
      else delay(2);
    }
    return got==n;
  }
  bool subscribe(const String &topic) {
    if(subscriptionsExpected_>=MAX_SUBSCRIPTIONS)return false;
    uint8_t body[280];size_t n=0;uint16_t id=nextPacketId();
    body[n++]=(uint8_t)(id>>8);body[n++]=(uint8_t)id;
    if (!appendString(body,n,sizeof(body),topic) || n>=sizeof(body))return false;
    body[n++]=1; // requested QoS 1
    if(!sendPacket(0x82,body,n))return false;
    subscriptionIds_[subscriptionsExpected_++]=id;
    return true;
  }
  void onPacket(uint8_t header,const uint8_t *body,size_t n) {
    uint8_t kind=header&0xF0;
    if (kind==0xD0) {awaitPing_=false;return;}
    if (kind==0x90 && n>=3) { // SUBACK: packet id + granted QoS
      const uint16_t id=((uint16_t)body[0]<<8)|body[1];
      for(int i=0;i<MAX_SUBSCRIPTIONS;++i)if(subscriptionIds_[i]==id) {
        subscriptionIds_[i]=0;
        if(n!=3 || body[2]!=1) {
          // Contract requires QoS1 subscriptions, QoS0 grant is not enough.
          subscriptionsDenied_=true;
          Serial.printf("[WCS MQTT] SUBACK rejected id=%u grant=%u\n",(unsigned)id,
                        (unsigned)(n>=3?body[2]:255));
        } else {
          ++subscriptionsAccepted_;
          Serial.printf("[WCS MQTT] SUBACK id=%u QoS1 OK\n",(unsigned)id);
        }
        break;
      }
      return;
    }
    if (kind==0x40 && n>=2) {
      uint16_t id=((uint16_t)body[0]<<8)|body[1];
      if (id==onlineMessageId_) {onlineConfirmed_=true;onlineMessageId_=0;}
      for (int i=0;i<MAX_INFLIGHT;++i) if (pending_[i].used && pending_[i].id==id) pending_[i].used=false;
      return;
    }
    if (kind!=0x30 || n<2) return;
    size_t tlen=((size_t)body[0]<<8)|body[1];
    if (n<2+tlen) return;
    String topic;topic.reserve(tlen);
    for (size_t i=0;i<tlen;++i) topic+=(char)body[2+i];
    size_t pos=2+tlen;uint16_t id=0;
    uint8_t qos=(header>>1)&3;
    if (qos) {if (n<pos+2) return;id=((uint16_t)body[pos]<<8)|body[pos+1];pos+=2;}
    String payload;payload.reserve(n-pos);
    for (size_t i=pos;i<n;++i) payload+=(char)body[i];
    if (closing_) return; // old session is being deliberately torn down
    if (deferCallbacks_) {
      // Bounded FIFO: if flooded, fail the connection rather than silently
      // ACK and lose a command. WCS re-synchronizes on the next ONLINE.
      if (deferredCount_>=MAX_DEFERRED) {
        lastError_="CONNECT_COMMAND_QUEUE_FULL";
        stop(); return;
      }
      Deferred &item=deferred_[deferredCount_++];
      item.topic=topic;item.payload=payload;item.qos=qos;item.id=id;
      return;
    }
    dispatch(topic,payload,qos,id);
  }
};
