#pragma once
// Bounded, dependency-free JSON object reader for WCS MQTT (UTF-8, RFC 8259).
// No substring key searches; only top-level members can drive a command.
#include <string>
#include <vector>
#include <stdint.h>
#include <limits.h>
#include <stddef.h>

namespace ErackJson {
inline bool validUtf8(const std::string &s) {
  for(size_t i=0;i<s.size();) {
    unsigned c=(unsigned char)s[i++]; if(c<128) continue;
    unsigned n=0, cp=0, min=0;
    if(c>=0xc2 && c<=0xdf){n=1;cp=c&31;min=0x80;}
    else if(c>=0xe0 && c<=0xef){n=2;cp=c&15;min=0x800;}
    else if(c>=0xf0 && c<=0xf4){n=3;cp=c&7;min=0x10000;}
    else return false;
    if(i+n>s.size())return false;
    while(n--){unsigned t=(unsigned char)s[i++];if((t&0xc0)!=0x80)return false;cp=(cp<<6)|(t&63);}
    if(cp<min || cp>0x10ffff || (cp>=0xd800 && cp<=0xdfff))return false;
  }
  return true;
}
inline void utf8(std::string &s,unsigned cp) {
  if(cp<0x80)s+=(char)cp;
  else if(cp<0x800){s+=(char)(0xc0|(cp>>6));s+=(char)(0x80|(cp&63));}
  else if(cp<0x10000){s+=(char)(0xe0|(cp>>12));s+=(char)(0x80|((cp>>6)&63));s+=(char)(0x80|(cp&63));}
  else {s+=(char)(0xf0|(cp>>18));s+=(char)(0x80|((cp>>12)&63));s+=(char)(0x80|((cp>>6)&63));s+=(char)(0x80|(cp&63));}
}
class Object {
  struct Field {std::string key; size_t start,end;};
  std::string s; size_t p=0; std::vector<Field> fields; bool ok=false;
  void ws(){while(p<s.size() && (s[p]==' '||s[p]=='\r'||s[p]=='\n'||s[p]=='\t'))++p;}
  bool eat(char c){ws();if(p<s.size()&&s[p]==c){++p;return true;}return false;}
  bool digit(){return p<s.size()&&s[p]>='0'&&s[p]<='9';}
  bool hex4(unsigned &x){x=0;for(int i=0;i<4;i++){if(p>=s.size())return false;char c=s[p++];int n=c>='0'&&c<='9'?c-'0':c>='a'&&c<='f'?c-'a'+10:c>='A'&&c<='F'?c-'A'+10:-1;if(n<0)return false;x=(x<<4)|n;}return true;}
  bool str(std::string &out){
    if(!eat('"'))return false;
    out.clear();while(p<s.size()){
      unsigned char c=s[p++];if(c=='"')return true;if(c<32)return false;
      if(c!='\\'){out+=(char)c;continue;}
      if(p>=s.size())return false;
      switch(s[p++]){
      case '"':out+='"';break;case '\\':out+='\\';break;case '/':out+='/';break;
      case 'b':out+='\b';break;case 'f':out+='\f';break;case 'n':out+='\n';break;case 'r':out+='\r';break;case 't':out+='\t';break;
      case 'u':{unsigned cp=0;if(!hex4(cp))return false;
        if(cp>=0xd800&&cp<=0xdbff){if(p+2>s.size()||s[p]!='\\'||s[p+1]!='u')return false;p+=2;unsigned lo;if(!hex4(lo)||lo<0xdc00||lo>0xdfff)return false;cp=0x10000+((cp-0xd800)<<10)+(lo-0xdc00);}
        else if(cp>=0xdc00&&cp<=0xdfff)return false;
        utf8(out,cp);break;}
      default:return false;
      }
    }return false;
  }
  bool literal(const char *v){size_t i=0;while(v[i]){if(p>=s.size()||s[p++]!=v[i++])return false;}return true;}
  bool number(){if(p<s.size()&&s[p]=='-')++p;if(!digit())return false;
    if(s[p]=='0')++p;else while(digit())++p;
    if(p<s.size()&&s[p]=='.'){++p;if(!digit())return false;while(digit())++p;}
    if(p<s.size()&&(s[p]=='e'||s[p]=='E')){++p;if(p<s.size()&&(s[p]=='+'||s[p]=='-'))++p;if(!digit())return false;while(digit())++p;}return true;}
  bool value(unsigned depth){ws();if(depth>12||p>=s.size())return false;std::string tmp;
    switch(s[p]){case '"':return str(tmp);case '{':return object(depth,false);case '[':{++p;if(eat(']'))return true;do{if(!value(depth+1))return false;if(eat(']'))return true;}while(eat(','));return false;}
      case 't':return literal("true");case 'f':return literal("false");case 'n':return literal("null");default:return number();}}
  bool object(unsigned depth,bool root){if(!eat('{'))return false;if(eat('}'))return true;
    do{std::string k;if(!str(k)||!eat(':'))return false;ws();size_t start=p;if(!value(depth+1))return false;size_t end=p;
      if(root){for(const auto &f:fields)if(f.key==k)return false;if(fields.size()>=64)return false;fields.push_back(Field{k,start,end});}
      if(eat('}'))return true;
    }while(eat(','));return false;}
  const Field *find(const char *key)const {if(ok)for(const auto &f:fields)if(f.key==key)return &f;return nullptr;}
public:
  Object(const char *data,size_t len):s(len<=2048?std::string(data,len):std::string()) {if(len>2048||!validUtf8(s))return;ok=object(0,true);ws();ok=ok&&p==s.size();}
  bool valid()const{return ok;}
  bool has(const char *k)const{return find(k)!=nullptr;}
  bool string(const char *k,std::string &out){const Field *f=find(k);if(!f)return false;p=f->start;std::string v;if(!str(v)||p!=f->end||v.find('\0')!=std::string::npos)return false;out=v;return true;}
  bool boolean(const char *k,bool &out)const{const Field *f=find(k);if(!f)return false;std::string v=s.substr(f->start,f->end-f->start);if(v=="true"){out=true;return true;}if(v=="false"){out=false;return true;}return false;}
  bool unsignedInt(const char *k,uint32_t &out)const{const Field *f=find(k);if(!f)return false;uint32_t n=0;for(size_t i=f->start;i<f->end;++i){char c=s[i];if(c<'0'||c>'9'||n>(UINT32_MAX-(c-'0'))/10u)return false;n=n*10u+(c-'0');}out=n;return true;}
  bool signedInt(const char *k,int &out)const{const Field *f=find(k);if(!f)return false;size_t i=f->start;bool neg=s[i]=='-';if(neg)++i;uint32_t n=0,lim=(uint32_t)INT_MAX+(neg?1u:0u);if(i==f->end)return false;for(;i<f->end;++i){char c=s[i];if(c<'0'||c>'9'||n>(lim-(c-'0'))/10u)return false;n=n*10u+(c-'0');}out=neg?(n==(uint32_t)INT_MAX+1u?INT_MIN:-(int)n):(int)n;return true;}
};
// Arduino String bridge is templated so the same parser is host-testable.
template<class S> inline bool readString(const S &s,const char *key,S &out){Object o(s.c_str(),s.length());std::string v;if(!o.string(key,v))return false;out=v.c_str();return true;}
template<class S> inline bool has(const S &s,const char *key){return Object(s.c_str(),s.length()).has(key);}
inline std::string escape(const std::string &s){std::string out;const char *hex="0123456789abcdef";for(unsigned char c:s){if(c=='"'||c=='\\'){out+='\\';out+=(char)c;}else if(c<32){out+="\\u00";out+=hex[c>>4];out+=hex[c&15];}else out+=(char)c;}return out;}
inline bool validLocation(const char *s,size_t n){
  if(n<7||n>64)return false;
  for(size_t i=0;i<n;++i){char c=s[i];if(!((c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='_'||c=='-'))return false;}
  // Existing rack prefix grammar, no change to rack numbering; 3x4, no zero padding.
  return s[n-6]=='-'&&s[n-5]=='F'&&s[n-4]>='1'&&s[n-4]<='3'&&s[n-3]=='-'&&s[n-2]=='C'&&s[n-1]>='1'&&s[n-1]<='4';
}
}
