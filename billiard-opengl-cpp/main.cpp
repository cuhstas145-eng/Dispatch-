#define GLFW_INCLUDE_GLU
#include <GLFW/glfw3.h>
#include <cmath>
#include <vector>
#include <string>
#include <algorithm>

struct V { double x=0,z=0; V operator+(V b)const{return{x+b.x,z+b.z};} V operator-(V b)const{return{x-b.x,z-b.z};} V operator*(double s)const{return{x*s,z*s};} };
double len(V a){return std::sqrt(a.x*a.x+a.z*a.z);}
constexpr double PI=3.141592653589793, R=.16, W=5.4, L=9.6;
struct Ball { V p,v; double spin=0; int color=0; bool alive=true,cue=false; };
std::vector<Ball> balls;
GLFWwindow* win=nullptr; GLUquadric* q=nullptr;
double aim=0,power=.55,spinValue=0,yaw=0,pitch=.72,dist=13.2,lastX=0,lastY=0; bool dragging=false;
float colors[15][3]={{.95f,.82f,.08f},{.08f,.25f,.85f},{.82f,.08f,.07f},{.42f,.12f,.65f},{.95f,.38f,.04f},{.05f,.48f,.20f},{.48f,.04f,.12f},{.08f,.08f,.08f},{.95f,.82f,.08f},{.08f,.25f,.85f},{.82f,.08f,.07f},{.42f,.12f,.65f},{.95f,.38f,.04f},{.05f,.48f,.20f},{.48f,.04f,.12f}};
bool moving(){for(auto& b:balls)if(b.alive&&len(b.v)>.012)return true;return false;}
Ball* cue(){for(auto& b:balls)if(b.cue&&b.alive)return &b;return nullptr;}
void reset(){balls.clear();balls.push_back({{0,2.65},{0,0},0,0,true,true});int n=0;for(int row=0;row<5;row++)for(int c=0;c<=row;c++)balls.push_back({{(c-row*.5)*R*2.08,-1.35-row*R*1.82},{0,0},0,n++%15,true,false});aim=0;}
void mat(float r,float g,float b,float shine=60){GLfloat d[]={r,g,b,1},s[]={.8f,.8f,.8f,1};glMaterialfv(GL_FRONT_AND_BACK,GL_AMBIENT_AND_DIFFUSE,d);glMaterialfv(GL_FRONT_AND_BACK,GL_SPECULAR,s);glMaterialf(GL_FRONT_AND_BACK,GL_SHININESS,shine);}
void box(double x,double y,double z,double sx,double sy,double sz,float r,float g,float b){glPushMatrix();glTranslated(x,y,z);glScaled(sx,sy,sz);mat(r,g,b,35);glBegin(GL_QUADS);
glNormal3d(0,1,0);glVertex3d(-.5,.5,-.5);glVertex3d(-.5,.5,.5);glVertex3d(.5,.5,.5);glVertex3d(.5,.5,-.5);
glNormal3d(0,-1,0);glVertex3d(-.5,-.5,.5);glVertex3d(-.5,-.5,-.5);glVertex3d(.5,-.5,-.5);glVertex3d(.5,-.5,.5);
glNormal3d(0,0,1);glVertex3d(-.5,-.5,.5);glVertex3d(.5,-.5,.5);glVertex3d(.5,.5,.5);glVertex3d(-.5,.5,.5);
glNormal3d(0,0,-1);glVertex3d(.5,-.5,-.5);glVertex3d(-.5,-.5,-.5);glVertex3d(-.5,.5,-.5);glVertex3d(.5,.5,-.5);
glNormal3d(1,0,0);glVertex3d(.5,-.5,.5);glVertex3d(.5,-.5,-.5);glVertex3d(.5,.5,-.5);glVertex3d(.5,.5,.5);
glNormal3d(-1,0,0);glVertex3d(-.5,-.5,-.5);glVertex3d(-.5,-.5,.5);glVertex3d(-.5,.5,.5);glVertex3d(-.5,.5,-.5);glEnd();glPopMatrix();}
void table(){glDisable(GL_LIGHTING);glColor3f(.07f,.09f,.11f);glBegin(GL_QUADS);glVertex3d(-100,-.65,-100);glVertex3d(100,-.65,-100);glVertex3d(100,-.65,100);glVertex3d(-100,-.65,100);glEnd();glEnable(GL_LIGHTING);
box(0,-.31,0,W+.58,.48,L+.58,.25f,.105f,.045f);box(0,-.045,0,W,.12,L,.025f,.34f,.18f);
for(double x:{-W/2,W/2})box(x,.13,0,.22,.25,L-.55,.025f,.20f,.105f);
for(double z:{-L/2,L/2}){box(-W/4,.13,z,W/2-.30,.25,.22,.025f,.20f,.105f);box(W/4,.13,z,W/2-.30,.25,.22,.025f,.20f,.105f);}
double px[]={-W/2,0,W/2,-W/2,0,W/2},pz[]={-L/2,-L/2,-L/2,L/2,L/2,L/2};for(int i=0;i<6;i++){glPushMatrix();glTranslated(px[i],.025,pz[i]);glRotated(-90,1,0,0);mat(.008f,.008f,.01f,4);gluDisk(q,0,.29,32,1);glPopMatrix();}}
void drawBall(const Ball& b){if(!b.alive)return;glPushMatrix();glTranslated(b.p.x,R+.025,b.p.z);mat(b.cue?.94f:colors[b.color][0],b.cue?.93f:colors[b.color][1],b.cue?.88f:colors[b.color][2],110);gluSphere(q,R,28,20);glPopMatrix();}
void drawCue(){Ball* b=cue();if(!b||moving())return;double dx=sin(aim),dz=-cos(aim);glPushMatrix();glTranslated(b->p.x-dx*2,R+.10,b->p.z-dz*2);glRotated(180-aim*180/PI,0,1,0);mat(.48f,.25f,.105f,55);glPushMatrix();glRotated(90,1,0,0);gluCylinder(q,.035,.062,3.55,18,2);glPopMatrix();glTranslated(0,0,1.78);mat(.12f,.34f,.52f,45);glPushMatrix();glRotated(90,1,0,0);gluCylinder(q,.035,.035,.12,16,1);glPopMatrix();glPopMatrix();}
void camera(int w,int h){glViewport(0,0,w,h);glMatrixMode(GL_PROJECTION);glLoadIdentity();gluPerspective(43,(double)w/std::max(1,h),.1,120);glMatrixMode(GL_MODELVIEW);glLoadIdentity();double cp=cos(pitch),sp=sin(pitch);gluLookAt(sin(yaw)*cp*dist,sp*dist,cos(yaw)*cp*dist,0,.35,0,0,1,0);}
void render(){int w,h;glfwGetFramebufferSize(win,&w,&h);camera(w,h);glClear(GL_COLOR_BUFFER_BIT|GL_DEPTH_BUFFER_BIT);GLfloat pos[]={0,5.8f,0,1},dif[]={1,.88f,.68f,1},amb[]={.28f,.28f,.28f,1};glLightfv(GL_LIGHT0,GL_POSITION,pos);glLightfv(GL_LIGHT0,GL_DIFFUSE,dif);glLightfv(GL_LIGHT0,GL_AMBIENT,amb);table();
glDisable(GL_LIGHTING);glColor3f(.15f,.17f,.18f);glPushMatrix();glTranslated(0,4.75,0);glRotated(90,1,0,0);gluCylinder(q,.22,.68,.38,32,1);glPopMatrix();glColor3f(1,.83f,.52f);glPushMatrix();glTranslated(0,4.43,0);gluSphere(q,.12,16,12);glPopMatrix();glEnable(GL_LIGHTING);
glEnable(GL_BLEND);glBlendFunc(GL_SRC_ALPHA,GL_ONE_MINUS_SRC_ALPHA);glDisable(GL_LIGHTING);for(auto& b:balls)if(b.alive){glColor4f(0,0,0,.12f);glPushMatrix();glTranslated(b.p.x,.018,b.p.z);glScaled(1,.02,1);gluDisk(q,0,R*1.6,24,1);glPopMatrix();}glEnable(GL_LIGHTING);glDisable(GL_BLEND);for(auto& b:balls)drawBall(b);drawCue();}
void physics(double dt){for(auto& b:balls){if(!b.alive)continue;b.p=b.p+b.v*dt;if(fabs(b.spin)>.01){double vx=b.v.x;b.v.x+=-b.v.z*b.spin*.025*dt;b.v.z+=vx*b.spin*.025*dt;}b.v=b.v*pow(.988,dt*60);if(len(b.v)<.009){b.v={0,0};b.spin*=.9;}
double xmin=-W/2+R+.1,xmax=W/2-R-.1,zmin=-L/2+R+.1,zmax=L/2-R-.1;bool middle=fabs(b.p.x)<.32;if(b.p.x<xmin){b.p.x=xmin;b.v.x=fabs(b.v.x)*.88;}if(b.p.x>xmax){b.p.x=xmax;b.v.x=-fabs(b.v.x)*.88;}if(b.p.z<zmin&&!middle){b.p.z=zmin;b.v.z=fabs(b.v.z)*.88;}if(b.p.z>zmax&&!middle){b.p.z=zmax;b.v.z=-fabs(b.v.z)*.88;}
double px[]={-W/2,0,W/2,-W/2,0,W/2},pz[]={-L/2,-L/2,-L/2,L/2,L/2,L/2};for(int i=0;i<6;i++)if(hypot(b.p.x-px[i],b.p.z-pz[i])<.30)b.alive=false;}
for(size_t i=0;i<balls.size();i++)for(size_t j=i+1;j<balls.size();j++){auto& a=balls[i];auto& b=balls[j];if(!a.alive||!b.alive)continue;V d=b.p-a.p;double dd=len(d),md=2*R;if(dd>1e-8&&dd<md){V n=d*(1/dd);double ov=md-dd;a.p=a.p-n*(ov*.5);b.p=b.p+n*(ov*.5);double rel=(b.v.x-a.v.x)*n.x+(b.v.z-a.v.z)*n.z;if(rel<0){double imp=-1.94*rel*.5;a.v=a.v-n*imp;b.v=b.v+n*imp;}}}}
void strike(){Ball* b=cue();if(!b||moving())return;b->v={sin(aim)*power*3.9,-cos(aim)*power*3.9};b->spin=spinValue;}
void key(GLFWwindow*,int k,int,int action,int){if(action!=GLFW_PRESS&&action!=GLFW_REPEAT)return;if(k==GLFW_KEY_ESCAPE)glfwSetWindowShouldClose(win,1);if(k==GLFW_KEY_SPACE)strike();if(k==GLFW_KEY_R)reset();if(k==GLFW_KEY_LEFT)aim-=.045;if(k==GLFW_KEY_RIGHT)aim+=.045;if(k==GLFW_KEY_UP)power=std::min(1.,power+.04);if(k==GLFW_KEY_DOWN)power=std::max(.1,power-.04);if(k==GLFW_KEY_Q)spinValue=std::max(-1.,spinValue-.1);if(k==GLFW_KEY_E)spinValue=std::min(1.,spinValue+.1);if(k==GLFW_KEY_A)yaw-=.06;if(k==GLFW_KEY_D)yaw+=.06;if(k==GLFW_KEY_W)pitch=std::min(1.25,pitch+.04);if(k==GLFW_KEY_S)pitch=std::max(.28,pitch-.04);}
void mouse(GLFWwindow* w,int button,int action,int){if(button==GLFW_MOUSE_BUTTON_LEFT){if(action==GLFW_PRESS){dragging=true;glfwGetCursorPos(w,&lastX,&lastY);}else dragging=false;}}
void cursor(GLFWwindow*,double x,double y){if(!dragging)return;double dx=x-lastX,dy=y-lastY;lastX=x;lastY=y;aim+=dx*.006;yaw+=dx*.002;pitch=std::clamp(pitch-dy*.002,.28,1.25);}
void scroll(GLFWwindow*,double,double y){dist=std::clamp(dist-y*.45,8.5,21.);}
int main(){if(!glfwInit())return 1;glfwWindowHint(GLFW_CONTEXT_VERSION_MAJOR,2);glfwWindowHint(GLFW_CONTEXT_VERSION_MINOR,1);win=glfwCreateWindow(1280,800,"3D Billiards — Native OpenGL C++",nullptr,nullptr);if(!win){glfwTerminate();return 1;}glfwMakeContextCurrent(win);glfwSwapInterval(1);glfwSetKeyCallback(win,key);glfwSetMouseButtonCallback(win,mouse);glfwSetCursorPosCallback(win,cursor);glfwSetScrollCallback(win,scroll);glEnable(GL_DEPTH_TEST);glEnable(GL_NORMALIZE);glEnable(GL_LIGHTING);glEnable(GL_LIGHT0);glShadeModel(GL_SMOOTH);glClearColor(.035f,.055f,.07f,1);GLfloat spec[]={.8f,.8f,.8f,1};glLightfv(GL_LIGHT0,GL_SPECULAR,spec);q=gluNewQuadric();gluQuadricNormals(q,GLU_SMOOTH);reset();double prev=glfwGetTime();while(!glfwWindowShouldClose(win)){double now=glfwGetTime(),dt=std::min(now-prev,.03);prev=now;physics(dt);render();glfwSwapBuffers(win);glfwPollEvents();}gluDeleteQuadric(q);glfwDestroyWindow(win);glfwTerminate();return 0;}
