#pragma once
#include <atomic>
#include <chrono>
#include <cstddef>
#include <exception>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <vector>

namespace qarvtk {
// Negotiation must not run on the frame-pump thread: a later receiver may wait
// for the first stream to deliver video before it answers another request.
// Publishing ready is a release/acquire handoff of the sender and its layout.
class HostStreamStartup {
 public:
  enum class State { pending, connecting, ready, failed };
  explicit HostStreamStartup(std::size_t count){
    for(std::size_t i=0;i<count;++i)results_.push_back(std::make_unique<Result>());
  }
  ~HostStreamStartup(){request_stop();join();}
  // done() turns true after one attempt per volume. With retry_delay the worker
  // then keeps retrying failed volumes, each retry_delay apart, while another
  // volume of this target is ready: a receiver stall between the first and a
  // later volume's attempt must not leave one workspace failed for good. With
  // no volume ready the owner retires and restarts the whole target instead.
  // The worker then runs until request_stop().
  template<class Connect,class Stopped>
  void start(Connect connect,Stopped stopped,std::optional<std::chrono::milliseconds> retry_delay=std::nullopt){
    worker_=std::thread([this,connect,stopped,retry_delay]{
      for(std::size_t i=0;i<results_.size()&&!stop_&&!stopped();++i)attempt(i,connect);
      done_.store(true,std::memory_order_release);
      if(!retry_delay)return;
      while(wait(*retry_delay,stopped)){
        if(!any_ready())continue;
        for(std::size_t i=0;i<results_.size()&&!stop_&&!stopped();++i)
          if(state(i)==State::failed)attempt(i,connect);
      }
    });
  }
  State state(std::size_t i) const {return results_.at(i)->state.load(std::memory_order_acquire);}
  bool ready(std::size_t i) const {return state(i)==State::ready;}
  std::string error(std::size_t i) const {
    const auto& result=*results_.at(i);std::lock_guard<std::mutex> lock(result.mutex);
    return state(i)==State::failed?result.error:std::string{};
  }
  // Completed attempts of volume i, failed or not; for diagnostics and tests.
  unsigned attempts(std::size_t i) const {return results_.at(i)->attempts.load();}
  bool done() const {return done_.load(std::memory_order_acquire);}
  bool stopping() const {return stop_.load();}
  void request_stop(){stop_=true;}
  // Caller cancels any blocking SDK operation before joining. Neither the
  // session nor callback/graphics state may be destroyed before join returns.
  void join(){if(worker_.joinable())worker_.join();}
 private:
  // The error is rewritten by a retry while the GUI thread may read it.
  struct Result {std::atomic<State> state{State::pending};std::atomic<unsigned> attempts{0};mutable std::mutex mutex;std::string error;};
  template<class Connect> void attempt(std::size_t i,const Connect& connect){
    auto& result=*results_[i];result.state=State::connecting;
    std::string error;
    try {connect(i);}
    catch(const std::exception& e){error=e.what();if(error.empty())error="Sender startup failed";}
    catch(...){error="Unknown sender startup failure";}
    ++result.attempts;
    if(error.empty()){result.state.store(State::ready,std::memory_order_release);return;}
    {std::lock_guard<std::mutex> lock(result.mutex);result.error=std::move(error);}
    result.state.store(State::failed,std::memory_order_release);
  }
  bool any_ready() const {
    for(std::size_t i=0;i<results_.size();++i)if(ready(i))return true;
    return false;
  }
  // Sleeps up to delay; false once a stop was requested.
  template<class Stopped> bool wait(std::chrono::milliseconds delay,const Stopped& stopped) const {
    const auto end=std::chrono::steady_clock::now()+delay;
    while(std::chrono::steady_clock::now()<end){
      if(stop_||stopped())return false;
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    return !stop_&&!stopped();
  }
  std::vector<std::unique_ptr<Result>> results_;
  std::atomic<bool> stop_{false},done_{false};
  std::thread worker_;
};
}
