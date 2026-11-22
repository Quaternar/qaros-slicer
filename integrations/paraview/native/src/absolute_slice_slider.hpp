#pragma once

#include <QProxyStyle>

class AbsoluteSliceSliderStyle final : public QProxyStyle {
public:
  int styleHint(StyleHint hint, const QStyleOption* option, const QWidget* widget,
                QStyleHintReturn* result) const override {
    if (hint == SH_Slider_AbsoluteSetButtons)
      return Qt::LeftButton;
    if (hint == SH_Slider_PageSetButtons)
      return Qt::NoButton;
    return QProxyStyle::styleHint(hint, option, widget, result);
  }
};
