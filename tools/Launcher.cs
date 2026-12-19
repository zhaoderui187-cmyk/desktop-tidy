using System;
using System.IO;
using System.Text;
using System.Windows.Forms;
using System.Diagnostics;
using System.Reflection;

[assembly: AssemblyTitle("Desktop Tidy")]
[assembly: AssemblyVersion("2.0.0.0")]
[assembly: AssemblyProduct("Desktop Tidy")]

static class Launcher {
    // Escape the argument for CommandLineToArgvW. Never invoke a command shell.
    static string Quote(string value) {
        var result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char ch in value) {
            if (ch == '\\') {
                ++slashes;
            } else {
                result.Append('\\', ch == '"' ? 2 * slashes + 1 : slashes);
                result.Append(ch);
                slashes = 0;
            }
        }
        return result.Append('\\', slashes * 2).Append('"').ToString();
    }

    [STAThread]
    static int Main(string[] args) {
        try {
            var home = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "runtime");
#if CENTER
            var script = "app.py";
#else
            var script = "widget.py";
#endif
            var spec = new ProcessStartInfo();
            spec.FileName = Path.Combine(home, "pythonw.exe");
            spec.WorkingDirectory = home;
            spec.CreateNoWindow = true;
            spec.UseShellExecute = false;
            var command = new StringBuilder("-B -X utf8 ").Append(Quote(Path.Combine(home, script)));
            foreach (var arg in args) command.Append(" ").Append(Quote(arg));
            spec.Arguments = command.ToString();
            Process.Start(spec);
            return 0;
        } catch (Exception ex) {
            MessageBox.Show("请解压完整安装包，并将 runtime 目录保留在启动程序旁。\n" + ex.Message,
                            "桌面整理", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
