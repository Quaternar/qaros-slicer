#pragma once

#include "absolute_slice_slider.hpp"

#include <QHBoxLayout>
#include <QLabel>
#include <QPushButton>
#include <QSignalBlocker>
#include <QSlider>
#include <QVBoxLayout>
#include <QWidget>

class OpenFOAMTimeControls final : public QWidget {
  enum Action { None, Seek, Toggle, Stop };
  QSlider* slider_;
  QLabel* time_;
  QPushButton* play_;
  Action action_ = None;
  int requested_step_ = 0;

public:
  explicit OpenFOAMTimeControls(QWidget* parent) : QWidget(parent) {
    auto* layout = new QVBoxLayout(this);
    layout->setContentsMargins(0, 0, 0, 0);
    auto* buttons = new QHBoxLayout;
    play_ = new QPushButton(tr("Play"), this);
    auto* stop = new QPushButton(tr("Stop"), this);
    time_ = new QLabel(this);
    buttons->addWidget(play_);
    buttons->addWidget(stop);
    buttons->addWidget(time_, 1, Qt::AlignRight);
    layout->addLayout(buttons);

    slider_ = new QSlider(Qt::Horizontal, this);
    slider_->setObjectName("openfoamTimeSlider");
    slider_->setTracking(false);
    slider_->setMinimumHeight(42);
    auto* style = new AbsoluteSliceSliderStyle;
    style->setParent(slider_);
    slider_->setStyle(style);
    layout->addWidget(slider_);
    play_->setMinimumHeight(36);
    stop->setMinimumHeight(36);
    connect(play_, &QPushButton::clicked, this, [this] { action_ = Toggle; });
    connect(stop, &QPushButton::clicked, this, [this] { action_ = Stop; });
    connect(slider_, &QSlider::valueChanged, this, [this](int step) {
      requested_step_ = step;
      action_ = Seek;
    });
  }

  void update_state(int count, int step, double time, bool playing, bool live_seek) {
    QSignalBlocker blocked(slider_);
    slider_->setTracking(live_seek);
    slider_->setRange(0, count - 1);
    if (!slider_->isSliderDown())
      slider_->setValue(step);
    time_->setText(tr("Time %1  ·  %2 / %3").arg(QString::number(time, 'g', 6)).arg(step + 1).arg(count));
    play_->setText(playing ? tr("Pause") : tr("Play"));
  }

  int take_action(int* step) {
    *step = requested_step_;
    const auto action = action_;
    action_ = None;
    return int(action);
  }
};
