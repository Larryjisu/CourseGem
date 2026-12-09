using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class Program
{
    [STAThread]
    private static int Main()
    {
        string directory = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            foreach (string relativePath in new[] {
                "local_app.py", "requirements.txt", "HUFS_Curator.cmd",
                Path.Combine("data", "index", "courses_clean.json"),
                Path.Combine("data", "index", "bm25_tokens.pkl")
            })
            {
                if (!File.Exists(Path.Combine(directory, relativePath)))
                {
                    throw new FileNotFoundException(
                        "ZIP 파일을 폴더 전체에 압축 해제한 뒤 이 폴더에서 실행해 주세요.\n"
                        + "필요한 파일: " + relativePath);
                }
            }

            string python = Path.Combine(directory, ".venv", "Scripts", "pythonw.exe");
            bool ready = File.Exists(python) &&
                         File.Exists(Path.Combine(directory, ".venv", "hufs-ready-onnx"));
            var start = new ProcessStartInfo
            {
                FileName = ready ? python : Path.Combine(Environment.SystemDirectory, "cmd.exe"),
                Arguments = ready ? "local_app.py" : "/d /c HUFS_Curator.cmd",
                WorkingDirectory = directory,
                UseShellExecute = false,
                CreateNoWindow = ready,
            };
            start.EnvironmentVariables["PYTHONUTF8"] = "1";
            start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            using (Process child = Process.Start(start))
            {
                if (child == null)
                {
                    throw new InvalidOperationException("앱 실행 프로세스를 시작하지 못했습니다.");
                }
            }
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "HUFS Curator", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
