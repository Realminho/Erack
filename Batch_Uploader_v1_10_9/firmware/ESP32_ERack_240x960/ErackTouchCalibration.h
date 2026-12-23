#pragma once
#include <stdint.h>
#include <math.h>
struct ErackCalPoint { double x,y; };
struct ErackCalTransform { float a,b,c,d,e,f; };
static inline ErackCalPoint erackCalApply(const ErackCalTransform &t, double x,double y) {
  return {t.a*x+t.b*y+t.c,t.d*x+t.e*y+t.f};
}
static inline bool erackCalValid(const ErackCalTransform &t) {
  return isfinite(t.a)&&isfinite(t.b)&&isfinite(t.c)&&isfinite(t.d)&&isfinite(t.e)&&isfinite(t.f)&&
    fabs(t.a)<0.2&&fabs(t.b)<0.2&&fabs(t.d)<0.2&&fabs(t.e)<0.2&&fabs(t.c)<10&&fabs(t.f)<10&&
    fabs(double(t.a)*t.e-double(t.b)*t.d)>1e-10;
}
// Three corners fit affine coefficients; remaining corner and center are independent checks.
static inline bool erackCalFit(const ErackCalPoint *raw,const ErackCalPoint *dst,ErackCalTransform &out) {
  double u=raw[1].x-raw[0].x,v=raw[1].y-raw[0].y,w=raw[2].x-raw[0].x,z=raw[2].y-raw[0].y;
  double det=u*z-v*w;
  if (!isfinite(det)||fabs(det)<100) return false;
  double dx=dst[1].x-dst[0].x,dy=dst[2].x-dst[0].x;
  double ex=dst[1].y-dst[0].y,ey=dst[2].y-dst[0].y;
  ErackCalTransform t;
  t.a=(dx*z-dy*v)/det; t.b=(u*dy-w*dx)/det;
  t.d=(ex*z-ey*v)/det; t.e=(u*ey-w*ex)/det;
  t.c=dst[0].x-t.a*raw[0].x-t.b*raw[0].y;
  t.f=dst[0].y-t.d*raw[0].x-t.e*raw[0].y;
  if (!erackCalValid(t)) return false;
  for(int i=0;i<5;++i) {
    ErackCalPoint p=erackCalApply(t,raw[i].x,raw[i].y);
    if (!isfinite(p.x)||!isfinite(p.y)||fabs(p.x-dst[i].x)>0.05||fabs(p.y-dst[i].y)>0.05) return false;
  }
  out=t;return true;
}
static inline ErackCalPoint erackCalPhysical(int x,int y,int w,int h,uint8_t rotation) {
  int px=x,py=y;
  switch(rotation&3) {case 1:px=w-1-y;py=x;break;case 2:px=w-1-x;py=h-1-y;break;case 3:px=y;py=h-1-x;break;}
  return {double(px)/(w-1),double(py)/(h-1)};
}
static inline void erackCalGui(ErackCalPoint p,int w,int h,uint8_t rotation,int &x,int &y) {
  double a=p.x<0?0:(p.x>1?1:p.x), b=p.y<0?0:(p.y>1?1:p.y);
  int px=int(a*(w-1)+0.5),py=int(b*(h-1)+0.5);
  switch(rotation&3) {default:case 0:x=px;y=py;break;case 1:x=py;y=w-1-px;break;case 2:x=w-1-px;y=h-1-py;break;case 3:x=h-1-py;y=px;break;}
}
