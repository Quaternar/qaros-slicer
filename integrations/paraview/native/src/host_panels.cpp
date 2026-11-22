#include "qarvtk/gl.hpp"
#include "qarvtk/host_panels.hpp"
#include "qarvtk/host_panel_input.hpp"
#include "qarvtk/host_panel_contact.hpp"
#include "qarvtk/host_wgl.hpp"
#include "qarvtk/gl_copy.hpp"
#include "wgl_callbacks.hpp"
#include "host_panel_config.hpp"
#include "host_panel_contact.hpp"
#if QARVTK_HOST_ONBOARDING_API
#include "host_hub.hpp"
#endif
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <mutex>
#include <sstream>
#include <iomanip>
#include <thread>
#include <vector>
#include <deque>
#include <cstring>

namespace qarvtk {
namespace {
using Clock=std::chrono::steady_clock;
template<class Id> std::string id_text(const Id& id){
  std::ostringstream out;out<<std::hex<<std::setfill('0');
  for(auto b:id.data)out<<std::setw(2)<<unsigned(b);
  return out.str();
}
void checked(QarResult result,const char* operation){
  if(qar_result_is_success(result))return;
  char text[1024]{};qar_result_message(result,text,sizeof(text));
  throw std::runtime_error(std::string(operation)+" ("+std::to_string(result.code)+"): "+text);
}
Frame mono_frame(const QarVideoFrameOpenGl& frame){
  if(frame.texture_views_count!=1||frame.textures_count<1||frame.textures_count>QAR_MAX_FRAME_TEXTURES)
    throw std::runtime_error("Panel sender did not provide one color view");
  const auto& v=frame.texture_views[0];
  if(v.data_type!=QAR_VIDEO_FRAME_VIEW_TYPE_COLOR||v.texture_format!=QAR_PIXEL_FORMAT_R8G8B8A8||
     v.eye!=QAR_VIDEO_FRAME_VIEW_EYE_NONE)
    throw std::runtime_error("Panel sender requires mono RGBA color");
  Frame out;
  for(size_t i=0;i<frame.textures_count;++i){const auto& t=frame.textures[i];
    out.textures.push_back({t.texture,t.size.width,t.size.height,t.size.array_layers});}
  out.views.push_back({Eye::left,Plane::color,v.texture_index,v.start_x,v.start_y,v.end_x,v.end_y,v.array_layer_index});
  return out;
}
}

struct HostPanel {
  std::string name;
  std::size_t index{};
  unsigned width{},height{},staging{};
  double x{},y{},z{},width_meters{},height_meters{};
  HGLRC source_context{};
  std::unique_ptr<HostSharedWgl> copying,graphics;
  std::unique_ptr<GlCopy> copier;
  std::unique_ptr<WglCallbacks> callbacks;
  Frame stage;
  // GUI only tries this lock. A busy encoder cannot stall the render thread.
  std::mutex gpu,status_mutex;
  std::atomic<bool> visible{true},closed{false},failed{false};
  std::atomic<uint64_t> generation{0};
  std::string state="Waiting for a rendered slice";
  std::string scope_note;
  bool interactive{};
  std::mutex input_mutex;
  std::deque<QarvtkPanelGesture> input;
  HostPanelInput input_mapper;
  HostPanelContact contact;
  std::atomic<bool> needs_hands{false};
  QarPose contact_pose=qar_pose_default();
  bool contact_pose_known{};
  uint64_t contact_pose_revision{},contact_releases{},contact_filtered{};
  std::vector<QarPeerId> input_peers;
  uint64_t input_epoch=1;
  uint64_t input_received{},input_accepted{},input_filtered{},input_invalid{},input_coalesced{};
  QarvtkPanelGesture last_input{};
  QarvtkPanelGesture last_drag{};
  bool had_drag{};
  void input_audience(const std::vector<QarPeerId>& peers){
    std::lock_guard<std::mutex> lock(input_mutex);
    input_peers=peers;input.clear();input_mapper.reset();contact.reset();needs_hands=false;++input_epoch;
  }
  ~HostPanel(){
    if(copying)try{WglBinding binding(*copying);copier.reset();if(staging)glDeleteTextures(1,&staging);}
      catch(...){copier.release();} // Owned context destruction releases its GL resources.
  }
  void initialize(){
    source_context=wglGetCurrentContext();const auto dc=wglGetCurrentDC();
    if(!source_context||!dc)throw std::runtime_error("Make the slice render window current first");
    copying=std::make_unique<HostSharedWgl>(dc,source_context);
    graphics=std::make_unique<HostSharedWgl>(dc,source_context);
    callbacks=std::make_unique<WglCallbacks>(graphics->dc,graphics->context);
    WglBinding binding(*copying);
    copier=std::make_unique<GlCopy>();
    glGenTextures(1,&staging);glBindTexture(GL_TEXTURE_2D,staging);
    glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MIN_FILTER,GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MAG_FILTER,GL_NEAREST);
    glTexImage2D(GL_TEXTURE_2D,0,GL_RGBA8,width,height,0,GL_RGBA,GL_UNSIGNED_BYTE,nullptr);
    if(glGetError()!=GL_NO_ERROR)throw std::runtime_error("Cannot allocate panel staging image");
    stage.textures.push_back({staging,width,height,1});
    stage.views.push_back({Eye::left,Plane::color,0,0,0,width,height,0});
  }
  void status(const std::string& value){std::lock_guard<std::mutex> lock(status_mutex);state=value;}
};

namespace {
// Lives only on the panel worker. The GUI never invokes SDK video/panel calls.
struct PanelStream {
  HostPanel& panel;
  QarSession* session{};
  QarVideoSender* sender{};
  QarGuiPanelId id=qar_gui_panel_id_default();
  QarStreamId stream_id=qar_stream_id_default();
  std::function<void(const std::string&)> log;
  bool created{},shown=true;
  bool suspended{};
  bool begin_logged{},first_frame_logged{};
  uint64_t last_generation{},sent{};
  Clock::time_point last_send{};
  std::vector<QarPeerId> audience;
  QarCancelToken* input_token{};
  PanelStream(HostPanel& p,QarSession* s,std::function<void(const std::string&)> l):panel(p),session(s),log(std::move(l)){}
  ~PanelStream(){
    if(input_token)qar_cancel_token_handle_destroy(input_token);
    if(panel.interactive)panel.input_audience({});
    if(created)qar_gui_panels_close_panel(session,&id);
    if(sender)qar_video_sender_handle_destroy(sender);
  }
#if QARVTK_HOST_PANEL_INPUT
  static void on_panel_update(QarGuiPanel* handle,void* context)noexcept{
    auto& panel=*static_cast<HostPanel*>(context);
    QarPose pose{};
    if(!handle||!qar_result_is_success(qar_gui_panel_get_pose(handle,&pose)))return;
    std::lock_guard<std::mutex> lock(panel.input_mutex);
    panel.contact_pose=pose;panel.contact_pose_known=true;++panel.contact_pose_revision;
  }
  static void on_gesture(QarGuiPanelGesture* handle,void* context)noexcept{
    auto& panel=*static_cast<HostPanel*>(context);
    try{
      {std::lock_guard<std::mutex> lock(panel.input_mutex);++panel.input_received;}
      QarvtkPanelGesture event{};QarPeerId peer{};
      QarGuiPanelGestureKind kind{};QarGesturePhase phase{};
      QarGuiPanelPoint point{},start{};QarHandedness hand{};uint8_t taps{};
      if(!qar_result_is_success(qar_gui_panel_gesture_get_lifecycle(handle,&peer,&event.gesture_id))||
         !qar_result_is_success(qar_gui_panel_gesture_get_classification(handle,&kind,&phase))||
         !qar_result_is_success(qar_gui_panel_gesture_get_positions(handle,&point,&start))){
        std::lock_guard<std::mutex> lock(panel.input_mutex);++panel.input_invalid;return;
      }
      qar_gui_panel_gesture_get_handedness(handle,&hand);
      qar_gui_panel_gesture_get_tap_count(handle,&taps);
      std::memcpy(event.peer,peer.data,sizeof(event.peer));
      event.kind=uint32_t(kind);event.phase=uint32_t(phase);event.hand=uint32_t(hand);
      event.tap_count=taps;event.x=point.x_pixels;event.y=point.y_pixels;
      std::lock_guard<std::mutex> lock(panel.input_mutex);
      panel.last_input=event;
      if(event.kind==3){panel.last_drag=event;panel.had_drag=true;}
      if(panel.closed||!panel.visible||std::none_of(panel.input_peers.begin(),panel.input_peers.end(),
         [&](const auto& p){return qar_peer_id_equals(&p,&peer);})){++panel.input_filtered;return;}
      const auto now=std::chrono::duration<double>(Clock::now().time_since_epoch()).count();
      const auto decision=panel.contact.offer(event,now);
      panel.needs_hands=panel.contact.needed();
      if(decision==HostPanelContact::Decision::drop){++panel.contact_filtered;return;}
      if(decision==HostPanelContact::Decision::repress){
        event.phase=0;start=point;
      }
      auto batch=panel.input_mapper.offer(event,start.x_pixels,start.y_pixels,now);
      for(unsigned i=0;i<batch.count;++i)
        panel.input_coalesced+=enqueue_panel_input(panel.input,batch.events[i]);
      if(panel.input.size()>128){
        panel.input.clear();panel.input_mapper.reset();panel.contact.reset();
        panel.contact.offer(event,now);panel.needs_hands=panel.contact.needed();++panel.input_epoch;
        batch=panel.input_mapper.offer(event,start.x_pixels,start.y_pixels,now);
        for(unsigned i=0;i<batch.count;++i)enqueue_panel_input(panel.input,batch.events[i]);
      }
      ++panel.input_accepted;
    }catch(...){} // A background SDK callback never propagates into the runtime.
  }
#endif
  void open(const std::vector<QarPeerId>& peers,const std::vector<QarPeerId>& visibility){
    if(peers.empty())throw std::invalid_argument("A slice panel needs a rendering target");
    log("PANEL_SENDER_CREATE name="+panel.name+" size="+std::to_string(panel.width)+"x"+std::to_string(panel.height)+" api=OpenGL views=1 eye=none format=RGBA8");
    auto gl=panel.callbacks->parameters();
    auto init=qar_video_sender_init_default();init.graphics_api=QAR_GRAPHICS_API_OPENGL;init.header.next=&gl.header;
    init.layout.textures_count=1;init.layout.views_count=1;
    init.layout.textures[0]={QAR_PIXEL_FORMAT_R8G8B8A8,panel.width,panel.height,1};
    init.layout.views[0]={0,0,panel.width,panel.height,0,0,QAR_PIXEL_FORMAT_R8G8B8A8,QAR_VIDEO_FRAME_VIEW_TYPE_COLOR,QAR_VIDEO_FRAME_VIEW_EYE_NONE};
    checked(qar_video_sender_create(session,&init,&sender),"create panel video sender");
    if(!sender)throw std::runtime_error("SDK returned a null panel sender");
    auto content=qar_gui_panel_stream_id_ext_default();
    checked(qar_video_sender_stream_id(sender,&content.stream_id),"get panel stream ID");
    stream_id=content.stream_id;
    log("PANEL_CONTENT_REQUEST name="+panel.name+" type=stream stream="+id_text(stream_id)+" targets="+std::to_string(peers.size()));
    auto gui=qar_gui_panel_init_default();gui.header.next=&content.header;gui.display_name=panel.name.c_str();
    gui.pose.position={float(panel.x),float(panel.y),float(panel.z)};
    // Panel front is local -Z; the room viewer starts on the +Z side.
    gui.pose.orientation={0.F,1.F,0.F,0.F};
    gui.size={float(panel.width_meters),float(panel.height_meters>0?panel.height_meters:panel.width_meters*panel.height/panel.width),1.F};
    gui.visible_to_peers=visibility.data();gui.visible_to_peer_count=visibility.size();
#if QARVTK_HOST_ONBOARDING_API
    QarPeerSpec* raw{};checked(qar_session_get_my_spec(session,&raw),"read panel owner");
    std::unique_ptr<QarPeerSpec,decltype(&qar_peer_spec_handle_destroy)> own(raw,qar_peer_spec_handle_destroy);
    if(!own)throw std::runtime_error("SDK returned a null panel owner");
    QarPeerId source{};checked(qar_peer_spec_get_id(own.get(),&source),"read panel owner ID");
    const auto common=host_resource_name(source,"panel",panel.index);gui.common_name=common.c_str();
    log("PANEL_CREATE_BEGIN name="+panel.name+" common="+common);
#else
    log("PANEL_CREATE_BEGIN name="+panel.name);
#endif
    checked(register_host_panel(session,gui,id,created,&stream_id),"register panel, bind current video stream and show it");
    checked(qar_gui_panels_update_pose(session,&id,&gui.pose),"set OpenFOAM panel pose");
#if QARVTK_HOST_PANEL_INPUT
    uint64_t pose_revision{};
    if(panel.interactive){
      checked(qar_cancel_token_create(&input_token),"create panel input cancellation");
      checked(qar_gui_panels_subscribe_panel_updates(session,&id,on_panel_update,&panel,input_token),"subscribe panel contact pose");
      std::lock_guard<std::mutex> lock(panel.input_mutex);pose_revision=panel.contact_pose_revision;
    }
    QarPose pose{};
    checked(apply_host_panel_audience(session,id,visibility,panel.interactive?&pose:nullptr),"restore exact panel audience");
    if(panel.interactive){
      std::lock_guard<std::mutex> lock(panel.input_mutex);
      if(pose_revision==panel.contact_pose_revision){panel.contact_pose=pose;panel.contact_pose_known=true;}
    }
#endif
    log("PANEL_STREAM_BOUND name="+panel.name+" stream="+id_text(stream_id));
    log("PANEL_SIZE_APPLIED name="+panel.name+" width_m="+std::to_string(gui.size.width_meters)+
        " height_m="+std::to_string(gui.size.height_meters)+" diagonal_inches="+
        std::to_string(std::hypot(gui.size.width_meters,gui.size.height_meters)/.0254));
    audience=visibility;
    if(panel.interactive){
#if QARVTK_HOST_PANEL_INPUT
      panel.input_audience(peers);
      checked(qar_gui_panels_subscribe_all_gesture_events(session,&id,on_gesture,&panel,input_token),"subscribe Qt panel input");
      log("PANEL_INPUT_SUBSCRIBED name="+panel.name);
#else
      throw std::runtime_error("This SDK does not provide Qt panel input");
#endif
    }
    for(const auto& peer:audience)log("PANEL_TARGET name="+panel.name+" peer="+id_text(peer));
    log("PANEL_CREATED name="+panel.name+" id="+id_text(id));
    panel.status("Waiting for panel receiver");
  }
  void sync_peers(const std::vector<QarPeerId>& peers,const std::vector<QarPeerId>& visibility){
    if(peers.empty())throw std::invalid_argument("An empty panel audience must be closed");
    std::vector<const QarPeerId*> additions,removals;
    for(const auto& peer:visibility)
      if(std::none_of(audience.begin(),audience.end(),[&](const auto& p){return qar_peer_id_equals(&p,&peer);}))
        additions.push_back(&peer);
    for(const auto& peer:audience)
      if(std::none_of(visibility.begin(),visibility.end(),[&](const auto& p){return qar_peer_id_equals(&p,&peer);}))removals.push_back(&peer);
    if(additions.empty()&&removals.empty()&&!suspended)return;
    if(!additions.empty()||!removals.empty())
      checked(qar_gui_panels_update_visible_to(session,&id,additions.data(),additions.size(),removals.data(),removals.size()),"update panel targets");
    for(const auto* peer:additions)log("PANEL_TARGET_ADDED name="+panel.name+" peer="+id_text(*peer));
    for(const auto* peer:removals)log("PANEL_TARGET_REMOVED name="+panel.name+" peer="+id_text(*peer));
    audience=visibility;
    if(panel.interactive)panel.input_audience(peers);
    suspended=false;
    last_generation=0; // Send a static slice again for the new receiver.
  }
  void suspend(){
    if(suspended)return;
    checked(qar_gui_panels_set_state(session,&id,QAR_GUI_PANEL_STATE_HIDDEN),"hide paused panel");
    shown=false;suspended=true;first_frame_logged=false;last_generation=0;
    if(panel.interactive)panel.input_audience({});
    panel.status("Waiting for a selected receiver");
  }
  void tick(){
    const bool visible=panel.visible.load();
    if(visible!=shown){
      checked(qar_gui_panels_set_state(session,&id,visible?QAR_GUI_PANEL_STATE_VISIBLE:QAR_GUI_PANEL_STATE_HIDDEN),"set panel visibility");
      shown=visible;if(visible)last_generation=0;
    }
    if(!visible)return;
    // The latest staged image replaces older video frames. A slow receiver
    // never builds a queue. Refresh a static image every 2 s for reconnects.
    const auto generation=panel.generation.load();
    if(!generation||(generation==last_generation&&Clock::now()-last_send<std::chrono::seconds(2)))return;
    std::unique_lock<std::mutex> lock(panel.gpu,std::try_to_lock);
    if(!lock)return;
    if(!begin_logged){log("PANEL_BEGIN_POLL name="+panel.name);begin_logged=true;}
    bool ready=false;auto result=qar_video_sender_try_begin_frame(sender,&ready);
    if(host_panel_frame_wait(result))return;
    checked(result,"begin panel frame");if(!ready)return;
    if(!first_frame_logged)log("PANEL_FRAME_ACQUIRED name="+panel.name);
    auto access=qar_video_frame_opengl_default();
    checked(qar_video_sender_frame_opengl(sender,&access),"access panel frame");
    {
      WglBinding binding(*panel.copying);
      panel.copier->copy_color({panel.staging,0,panel.width,panel.height},mono_frame(access),true);
      panel.copier->finish();
    }
    if(!first_frame_logged)log("PANEL_FRAME_COPIED name="+panel.name);
    checked(qar_video_sender_show_frame(sender),"show panel frame");
    const bool first=!first_frame_logged;
    if(first){log("PANEL_FIRST_FRAME name="+panel.name);first_frame_logged=true;}
    last_generation=panel.generation.load();last_send=Clock::now();++sent;
    if(first||sent%30==0)panel.status("Live "+std::to_string(panel.width)+" x "+std::to_string(panel.height)+"; "+std::to_string(sent)+" frames");
  }
};
}

struct HostPanels::Impl {
  HostPanels* panel_api{};
  struct HandSource { QarSession* session; QarRenderSender* sender; QarAppVolumeId volume; QarPeerId target; };
  std::mutex hand_mutex;
  std::vector<HandSource> hand_sources;
  DWORD owner=GetCurrentThreadId();
  std::function<void(const std::string&)> log;
  std::mutex list_mutex;
  // Contexts/windows are created and destroyed on the GUI thread. Closed
  // sources stay owned until Stop; the bounded list prevents layout churn leaks.
  std::vector<std::unique_ptr<HostPanel>> panels;
  std::vector<QarPeerId> peers;
  std::vector<QarPeerId> visibility;
  std::string scope_note;
  std::thread worker;
  std::atomic<bool> stopping{false};
  void gui()const{if(GetCurrentThreadId()!=owner)throw std::runtime_error("Panel API must run on the Slicer GUI thread");}
  HostPanel& get(HostPanel* p){
    gui();std::lock_guard<std::mutex> lock(list_mutex);
    if(!p||std::none_of(panels.begin(),panels.end(),[&](const auto& v){return v.get()==p;}))throw std::invalid_argument("Invalid preview panel handle");
    return *p;
  }
  void run(QarSession* session)noexcept{
    std::vector<std::unique_ptr<PanelStream>> streams;
    auto next_hands=Clock::time_point{};
    try{
      while(!stopping){
        std::vector<HostPanel*> snapshot;
        std::vector<QarPeerId> audience;
        std::vector<QarPeerId> visible_to;
        {std::lock_guard<std::mutex> lock(list_mutex);for(auto& p:panels)snapshot.push_back(p.get());audience=peers;visible_to=visibility;}
        if(Clock::now()>=next_hands){
          if(std::any_of(snapshot.begin(),snapshot.end(),[](auto* p){return p->needs_hands.load();})){
            // GetLastHands reads a separate cached data stream. Keep sender
            // handles alive under this lock even during receiver retirement.
            std::lock_guard<std::mutex> lock(hand_mutex);
            for(const auto& source:hand_sources)
              panel_api->sample_hands(source.session,source.sender,source.volume,source.target);
          }
          next_hands=Clock::now()+std::chrono::milliseconds(33);
        }
        streams.resize(snapshot.size());
        if(audience.empty()){
          for(std::size_t i=0;i<streams.size();++i)if(streams[i]){
            try{streams[i]->suspend();}
            catch(const std::exception& e){
              snapshot[i]->failed=true;snapshot[i]->status(std::string("Error: ")+e.what());
              log("PANEL_ERROR "+snapshot[i]->name+": "+e.what());streams[i].reset();
            }
          }
          std::this_thread::sleep_for(std::chrono::milliseconds(5));continue;
        }
        for(size_t i=0;i<snapshot.size()&&!stopping;++i){
          auto& p=*snapshot[i];
          if(p.closed||p.failed){streams[i].reset();continue;}
          try{
            if(streams[i])streams[i]->sync_peers(audience,visible_to);
            if(!p.generation||!p.visible){if(streams[i])streams[i]->tick();continue;}
            if(!streams[i]){
              auto next=std::make_unique<PanelStream>(p,session,log);
              next->open(audience,visible_to);streams[i]=std::move(next);
              log("PANEL_OPEN "+p.name+" "+std::to_string(p.width)+"x"+std::to_string(p.height));
            }
            streams[i]->tick();
          }catch(const std::exception& e){p.failed=true;p.status(std::string("Error: ")+e.what());streams[i].reset();log("PANEL_ERROR "+p.name+": "+e.what());}
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
      }
    }catch(const std::exception& e){
      stopping=true;
      log(std::string("PANEL_WORKER_ERROR ")+e.what());
      std::lock_guard<std::mutex> lock(list_mutex);for(auto& p:panels){p->failed=true;p->status(e.what());}
    }
    streams.clear(); // Close panels and senders before session/library teardown.
    log("Panel worker exited");
  }
};
HostPanels::HostPanels(std::function<void(const std::string&)> log):impl_(std::make_unique<Impl>()){impl_->log=std::move(log);impl_->panel_api=this;}
HostPanels::~HostPanels(){request_stop();join();}
HostPanel* HostPanels::create(const char* name,unsigned w,unsigned h,double x,double y,double z,double width_meters,bool interactive,double height_meters){
  impl_->gui();
  if(impl_->stopping)throw std::runtime_error("Panel transport is stopping");
  if(!name||!*name||std::string(name).size()>128||w<16||h<16||w>768||h>768||w%2||h%2)
    throw std::invalid_argument("Panel needs a name and even 16..768 pixel dimensions");
  for(double v:{x,y,z,width_meters,height_meters})if(!std::isfinite(v)||std::abs(v)>1e12)throw std::invalid_argument("Invalid panel placement");
  if(width_meters<=0)throw std::invalid_argument("Invalid panel width");
  {std::lock_guard<std::mutex> lock(impl_->list_mutex);if(impl_->panels.size()>=16)throw std::runtime_error("Slice views were recreated too often; restart streaming to recreate panels");}
  auto p=std::make_unique<HostPanel>();p->name=name;p->width=w;p->height=h;p->x=x;p->y=y;p->z=z;p->width_meters=width_meters;p->height_meters=height_meters;p->interactive=interactive;p->initialize();
  auto* result=p.get();{std::lock_guard<std::mutex> lock(impl_->list_mutex);p->index=impl_->panels.size();p->scope_note=impl_->scope_note;impl_->panels.push_back(std::move(p));}return result;
}
int HostPanels::capture(HostPanel* handle,unsigned texture,unsigned w,unsigned h,const ColorRegion* region){
  auto& p=impl_->get(handle);
  if(p.failed)throw std::runtime_error(status(handle));
  if(impl_->stopping||p.closed||!p.visible)return 0;
  if(wglGetCurrentContext()!=p.source_context)throw std::runtime_error("Slice OpenGL context changed; recreate its panel");
  if(!texture||!w||!h)throw std::invalid_argument("Empty slice texture");
  std::unique_lock<std::mutex> lock(p.gpu,std::try_to_lock);if(!lock)return 0;
  glFinish(); // Finish only existing host writes; never ask VTK to render again.
  {WglBinding binding(*p.copying);p.copier->copy_color({texture,0,w,h},p.stage,false,true,region);p.copier->finish();}
  ++p.generation;return 1;
}
int HostPanels::capture_rgba(HostPanel* handle,const uint8_t* pixels,unsigned w,unsigned h,unsigned stride){
  auto& p=impl_->get(handle);
  if(!p.interactive||!pixels||w!=p.width||h!=p.height||stride<w*4||stride%4)
    throw std::invalid_argument("Invalid Qt panel RGBA buffer");
  if(p.failed)throw std::runtime_error(status(handle));
  if(impl_->stopping||p.closed||!p.visible)return 0;
  std::unique_lock<std::mutex> lock(p.gpu,std::try_to_lock);if(!lock)return 0;
  WglBinding binding(*p.copying);
  glBindTexture(GL_TEXTURE_2D,p.staging);
  glPixelStorei(GL_UNPACK_ALIGNMENT,4);glPixelStorei(GL_UNPACK_ROW_LENGTH,stride/4);
  glTexSubImage2D(GL_TEXTURE_2D,0,0,0,w,h,GL_RGBA,GL_UNSIGNED_BYTE,pixels);
  glPixelStorei(GL_UNPACK_ROW_LENGTH,0);
  if(glGetError()!=GL_NO_ERROR)throw std::runtime_error("Cannot upload Qt panel image");
  glFinish();++p.generation;return 1;
}
int HostPanels::gestures(HostPanel* handle,QarvtkPanelGesture* out,unsigned capacity,uint64_t& epoch){
  auto& p=impl_->get(handle);
  if(!out||!capacity||capacity>128)throw std::invalid_argument("Invalid panel input buffer");
  std::lock_guard<std::mutex> lock(p.input_mutex);epoch=p.input_epoch;
  if(p.closed||!p.visible){p.input.clear();return 0;}
  const auto count=std::min<std::size_t>(capacity,p.input.size());
  for(std::size_t i=0;i<count;++i){out[i]=p.input.front();p.input.pop_front();}
  return int(count);
}
void HostPanels::visible(HostPanel* handle,bool visible){
  auto& p=impl_->get(handle);p.visible=visible;
  if(!visible){std::lock_guard<std::mutex> lock(p.input_mutex);p.input.clear();p.input_mapper.reset();p.contact.reset();p.needs_hands=false;++p.input_epoch;}
}
void HostPanels::close(HostPanel* p){impl_->get(p).closed=true;}
std::string HostPanels::status(HostPanel* handle){
  auto& p=impl_->get(handle);std::string state;
  {std::lock_guard<std::mutex> lock(p.status_mutex);state=p.state;if(p.interactive&&!p.scope_note.empty())state+="; "+p.scope_note;}
  if(p.interactive){
    std::lock_guard<std::mutex> lock(p.input_mutex);
    state+="; input received="+std::to_string(p.input_received)+" accepted="+std::to_string(p.input_accepted)+
      " filtered="+std::to_string(p.input_filtered)+" invalid="+std::to_string(p.input_invalid);
    state+=" coalesced="+std::to_string(p.input_coalesced);
    state+=" contact_samples="+std::to_string(p.contact.samples())+" contact_releases="+std::to_string(p.contact_releases)+" contact_filtered="+std::to_string(p.contact_filtered);
    if(p.input_received)state+=" last="+std::to_string(p.last_input.kind)+"/"+std::to_string(p.last_input.phase)+
      " pixel="+std::to_string(p.last_input.x)+","+std::to_string(p.last_input.y);
    if(p.had_drag)state+=" last_drag="+std::to_string(p.last_drag.gesture_id)+"/"+std::to_string(p.last_drag.phase);
  }
  return state;
}
void HostPanels::start(QarSession* session,const std::vector<QarPeerId>& peers,const std::vector<QarPeerId>& visibility,const std::string& scope_note){
  if(impl_->worker.joinable())throw std::runtime_error("Panel worker already started");
  if(peers.empty())throw std::invalid_argument("A slice panel needs a rendering target");
  set_peers(peers,visibility,scope_note);
  impl_->worker=std::thread([this,session]{impl_->run(session);});
}
void HostPanels::add_peers(const std::vector<QarPeerId>& peers){
  // An empty QAROS audience means everyone, not nobody. Never create a panel
  // with an empty list or remove its last target during a disconnect.
  if(peers.empty())throw std::invalid_argument("A slice panel needs a rendering target");
  std::lock_guard<std::mutex> lock(impl_->list_mutex);
  for(const auto& peer:peers)
    if(std::none_of(impl_->peers.begin(),impl_->peers.end(),[&](const auto& p){return qar_peer_id_equals(&p,&peer);}))
      impl_->peers.push_back(peer);
  impl_->visibility=impl_->peers;
}
void HostPanels::request_stop(){impl_->stopping=true;}
void HostPanels::add_hand_source(QarSession* session,QarRenderSender* sender,const QarAppVolumeId& volume,const QarPeerId& target){
  std::lock_guard<std::mutex> lock(impl_->hand_mutex);
  if(std::none_of(impl_->hand_sources.begin(),impl_->hand_sources.end(),[&](const auto& source){return source.sender==sender;}))
    impl_->hand_sources.push_back({session,sender,volume,target});
}
void HostPanels::remove_hand_source(QarRenderSender* sender){
  std::lock_guard<std::mutex> lock(impl_->hand_mutex);
  auto& sources=impl_->hand_sources;
  sources.erase(std::remove_if(sources.begin(),sources.end(),[&](const auto& source){return source.sender==sender;}),sources.end());
}
void HostPanels::sample_hands(QarSession* session,QarRenderSender* sender,const QarAppVolumeId& volume,const QarPeerId& target){
#if QARVTK_HOST_PANEL_INPUT
  std::array<HostPanel*,16> panels{};unsigned count{};
  {std::lock_guard<std::mutex> lock(impl_->list_mutex);
   for(const auto& p:impl_->panels)if(p->interactive&&p->needs_hands&&!p->closed)panels[count++]=p.get();}
  if(!count)return;
  auto hands=qar_device_hand_with_joints_default();
  if(!qar_result_is_success(qar_render_sender_last_hands(sender,&hands))||
     !qar_peer_id_equals(&hands.device_id,&target))return;
  if(!hands.left_hand.is_tracked&&!hands.right_hand.is_tracked)return;
  QarPose room{},app{};float scale{};
  if(!qar_result_is_success(qar_app_volume_get_latest_pose(session,&volume,&room))||
     !qar_result_is_success(qar_app_volume_get_latest_app_pose(session,&volume,&app))||
     !qar_result_is_success(qar_app_volume_get_latest_app_scale(session,&volume,&scale)))return;
  const auto now=std::chrono::duration<double>(Clock::now().time_since_epoch()).count();
  for(unsigned index=0;index<count;++index){
    auto* panel=panels[index];
    std::lock_guard<std::mutex> lock(panel->input_mutex);
    if(!panel->contact_pose_known)continue;
    for(unsigned hand=1;hand<=2;++hand){
      const auto& joints=hand==1?hands.left_hand:hands.right_hand;
      const auto& tip=joints.joint_locations[QAR_HAND_JOINT_INDEX_TIP_EXT];
      if(!joints.is_tracked||!(tip.location_flags&2))continue;
      const auto point=contact_room_point(room,app,scale,tip.pose.position);
      if(!point)continue;
      const auto distance=contact_front_distance(panel->contact_pose,*point);
      if(!distance)continue;
      const auto canceled=panel->contact.sample(target.data,hand,hands.device_timestamp.unix_ns,*distance,now,double(tip.radius)*scale);
      if(canceled){
        panel->input_mapper.cancel(*canceled);
        enqueue_panel_input(panel->input,*canceled);
        ++panel->contact_releases;
        if(panel->input.size()>128){
          panel->input.clear();panel->input_mapper.reset();panel->contact.reset();
          panel->needs_hands=false;++panel->input_epoch;
        }
      }
    }
  }
#endif
}
void HostPanels::set_peers(const std::vector<QarPeerId>& peers,const std::vector<QarPeerId>& visibility,const std::string& scope_note){
  std::lock_guard<std::mutex> lock(impl_->list_mutex);impl_->peers=peers;
  impl_->visibility=visibility.empty()?peers:visibility;impl_->scope_note=scope_note;
  for(auto& panel:impl_->panels){std::lock_guard<std::mutex> status_lock(panel->status_mutex);panel->scope_note=scope_note;}
}
void HostPanels::join(){if(impl_->worker.joinable())impl_->worker.join();}
}
