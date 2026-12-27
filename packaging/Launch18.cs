using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Threading;
using System.Windows.Forms;
using System.Runtime.InteropServices;

[assembly: AssemblyProduct("顺单打印工作台")]

class Launch18 {
    static readonly Assembly Self = Assembly.GetExecutingAssembly();
    static readonly string MainName = "顺单打印工作台.exe";
    static readonly bool Guard = Environment.GetEnvironmentVariable("SHUNDAN_ISOLATED_SMOKE_TEST") == "1";
    static readonly Dictionary<string,string> Files = new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateDirectory(string path, ref SecurityAttributes security);
    [StructLayout(LayoutKind.Sequential)]
    struct SecurityAttributes {
        public int size;
        public IntPtr descriptor;
        public int inherit;
    }
    static void CreatePrivate(string path) {
        string sid=WindowsIdentity.GetCurrent().User.Value;
        var descriptor=new System.Security.AccessControl.RawSecurityDescriptor(
            "D:P(A;OICI;FA;;;"+sid+")(A;OICI;FA;;;SY)");
        var data=new byte[descriptor.BinaryLength];
        descriptor.GetBinaryForm(data,0);
        GCHandle pin=GCHandle.Alloc(data,GCHandleType.Pinned);
        try {
            SecurityAttributes sa=new SecurityAttributes();
            sa.size=Marshal.SizeOf(sa);
            sa.descriptor=pin.AddrOfPinnedObject();
            if (!CreateDirectory(path,ref sa)) throw new IOException("无法建立受保护的程序目录。");
        } finally { pin.Free(); }
    }

    static string Hash(Stream input) {
        using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(input)).Replace("-","").ToLowerInvariant();
    }

    static string ReadManifest() {
        using (var stream = Self.GetManifestResourceStream("manifest")) {
            var digest = Hash(stream);
            if (digest != Release.Manifest) throw new InvalidDataException("内置清单损坏，请重新复制完整的 EXE。");
            stream.Position = 0;
            using (var reader = new StreamReader(stream)) {
                string line;
                while ((line = reader.ReadLine()) != null) {
                    string name = line.Substring(65).Replace('/', '\\');
                    if (name.Contains(":") || name.Contains("..") || Path.IsPathRooted(name)) throw new InvalidDataException();
                    Files.Add(name,line.Substring(0,64));
                }
            }
            if (!Files.ContainsKey(MainName)) throw new InvalidDataException();
            return digest.Substring(0,16);
        }
    }

    static void Safe(string path) {
        var info = new DirectoryInfo(path);
        for (;info!=null;info=info.Parent) {
            try {
                if ((File.GetAttributes(info.FullName)&FileAttributes.ReparsePoint)!=0)
                    throw new InvalidDataException("路径含有链接，已停止释放。");
            } catch(FileNotFoundException) {} catch(DirectoryNotFoundException) {}
        }
    }

    static int Inspect(string root, string dir) {
        int count=0;
        foreach (string p in Directory.EnumerateFileSystemEntries(dir)) {
            FileAttributes a=File.GetAttributes(p);
            if ((a & FileAttributes.ReparsePoint)!=0) throw new InvalidDataException("程序目录存在链接。");
            if ((a & FileAttributes.Directory)!=0) {
                count+=Inspect(root,p);
                continue;
            }
            string expected;
            if (!Files.TryGetValue(p.Substring(root.Length+1),out expected))
                throw new InvalidDataException("同名目录含有其他文件，已保留。");
            using (Stream f=File.OpenRead(p))
                if (Hash(f)!=expected) throw new InvalidDataException("程序文件校验失败：" + Path.GetFileName(p));
            count++;
        }
        return count;
    }

    static void Verify(string root) {
        Safe(root);
        if (Inspect(root,root)!=Files.Count) throw new InvalidDataException("程序文件不完整。");
    }

    static string Install(string home) {
        string key = ReadManifest();
        string baseDir = Path.GetFullPath(Path.Combine(home,"顺单程序"));
        Safe(baseDir);
        if(!Directory.Exists(baseDir)) CreatePrivate(baseDir);
        string target = null;
        for(int i=0;i<100;i++) {
            target=Path.Combine(baseDir,"v"+Release.Version+"-"+key+(i==0?"":"-"+i));
            if (!Directory.Exists(target) && !File.Exists(target)) break;
            try { Verify(target); return target; }
            catch(IOException) {} catch(InvalidDataException) {} catch(UnauthorizedAccessException) {}
            if(i==99) throw new IOException("同名目录过多，未覆盖任何旧目录。");
        }
        string stage=Path.Combine(baseDir,".opening-"+Guid.NewGuid().ToString("N").Substring(0,12));
        CreatePrivate(stage);
        Safe(stage);
        using (var payload=Self.GetManifestResourceStream("payload")) {
            if (Hash(payload)!=Release.Zip) throw new InvalidDataException("压缩包校验失败，请重新复制 EXE。");
            payload.Position=0;
            using (var zip = new ZipArchive(payload,ZipArchiveMode.Read)) {
                foreach (var entry in zip.Entries) {
                    string name=entry.FullName.Replace('/','\\');
                    if(!Files.ContainsKey(name)) throw new InvalidDataException("缺少清单记录 "+name);
                    string path=Path.GetFullPath(Path.Combine(stage,name));
                    if (!path.StartsWith(stage+"\\", StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("程序路径不匹配 "+name);
                    Directory.CreateDirectory(Path.GetDirectoryName(path));
                    using(var input=entry.Open())
                    using(var output=new FileStream(path,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
                        input.CopyTo(output);
                        output.Flush(true);
                    }
                }
            }
        }
        // A transient sharing violation during the final rename can follow
        // a scan of recently written files. Keep the verification and
        // no-overwrite guarantees on every attempt.
        for(int attempt=0;;attempt++) {
            if(attempt!=0) {
                Safe(baseDir);
                Thread.Sleep(120*attempt);
            }
            Verify(stage);
            try {
                Directory.Move(stage,target);
                return target;
            } catch(Exception e) {
                int code=e.HResult & 0xffff;
                if(attempt>=2 || !(e is IOException || e is UnauthorizedAccessException)
                        || (code!=5 && code!=32 && code!=33)
                        || Directory.Exists(target) || File.Exists(target)) throw;
            }
        }
    }

    [STAThread] static int Main() {
        try {
            if (!Environment.Is64BitOperatingSystem || !File.Exists(Path.Combine(Environment.SystemDirectory,"icuuc.dll")))
                throw new Exception("需要完整的 Windows 10 1809 或更高版本 x64 及系统 ICU 组件。");
            string home = Guard ? Environment.GetEnvironmentVariable("LOCALAPPDATA") :
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (String.IsNullOrEmpty(home) || (Guard && !home.StartsWith("D:",StringComparison.OrdinalIgnoreCase)))
                throw new Exception("用户本地目录异常。");
            string root;
            using(var mutex=new Mutex(false,@"Local\ShunDan-open-"+Release.Version+"-"+WindowsIdentity.GetCurrent().User.Value)) {
                bool locked;
                try { locked=mutex.WaitOne(0); } catch(AbandonedMutexException) { locked=true; }
                if(!locked) return 0;
                try {
                    Form form=null;
                    if(!Guard) {
                        form=new Form();
                        form.Text="顺单打印工作台 v"+Release.Version;
                        form.StartPosition=FormStartPosition.CenterScreen;
                        form.Width=390; form.Height=120;
                        form.FormBorderStyle=FormBorderStyle.FixedDialog;
                        form.ControlBox=false;
                        var hint=new Label();
                        hint.Text="正在校验并打开正式版，首次释放需要一点时间…";
                        hint.AutoSize=true;hint.Left=22;hint.Top=34;
                        form.Controls.Add(hint);form.Show();form.Refresh();
                    }
                    root=Install(home);
                    if(form!=null) form.Close();
                    var start=new ProcessStartInfo(Path.Combine(root,MainName));
                    start.UseShellExecute=false; start.WorkingDirectory=root;
                    start.EnvironmentVariables["SHUNDAN_ORIGIN"]=Self.Location;
                    start.EnvironmentVariables["LOCALAPPDATA"]=home;
                    using(var app=Process.Start(start)) {
                        if(Guard) { app.WaitForExit();return app.ExitCode; }
                        if(app.WaitForExit(2400) && app.ExitCode!=0 && app.ExitCode!=2)
                            throw new Exception("主程序未能启动。请检查 Windows x64 组件与安全软件。");
                    }
                } finally { mutex.ReleaseMutex(); }
            }
            return 0;
        } catch(Exception e) {
            if(!Guard) MessageBox.Show("启动未完成。原有作业和程序目录保留。\n"+e.Message+
                "\n请检查当前账户的本地目录、可用空间和完整安装文件。","顺单打印工作台",MessageBoxButtons.OK,MessageBoxIcon.Warning);
            else Console.Error.WriteLine(e.ToString());
            return 1;
        }
    }
}
