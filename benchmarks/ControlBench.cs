using System;
using System.IO;
using System.Drawing;
using System.Windows.Forms;
class ControlBench {
    [STAThread] static void Main() {
        Application.EnableVisualStyles();
        var f = new Form { Text="YCU Bench 020", StartPosition=FormStartPosition.CenterScreen, ClientSize=new Size(380,144), FormBorderStyle=FormBorderStyle.FixedSingle, MaximizeBox=false, Font=new Font("Segoe UI",11), TopMost=true };
        var b=new Button {Text="Count",Left=16, Top=15, Width=125,Height=44};
        var l=new Label {Text="Clicks 0",Left=160, Top=25,Width=205, Height=32};
        var t=new TextBox {AccessibleName="Sample",Left=16,Top=82,Width=348,Height=38,Multiline=true};
        int n=0;
        b.Click+=delegate {l.Text="Clicks "+(++n);};
        f.Controls.AddRange(new Control[]{b,l,t});
        var timer=new Timer{Interval=420000};
        timer.Tick+=delegate{f.Close();}; timer.Start();
        Application.Run(f);
    }
}
