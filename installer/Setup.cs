using System;
using System.IO;
using System.Diagnostics;
using System.Windows.Forms;
using System.IO.Compression;
using System.Threading;
class App {
 [STAThread] static int Main(string[] args){
 try {
#if SETUP
 bool test=args.Length==1 && args[0]=="--test";
 string root=test?Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"test install"):Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Programs","CourseGem");
 Directory.CreateDirectory(root);
 string dir=Path.Combine(root,"app-"+Guid.NewGuid().ToString("N").Substring(0,10));
 Directory.CreateDirectory(dir);
 string exe=Application.ExecutablePath;
 Form form=new Form{Icon=System.Drawing.Icon.ExtractAssociatedIcon(exe),Text="CourseGem",Width=430,Height=110,StartPosition=FormStartPosition.CenterScreen,ControlBox=false};
 ProgressBar bar=new ProgressBar{Dock=DockStyle.Fill,Style=ProgressBarStyle.Marquee};
 form.Controls.Add(bar);
 Exception failure=null;
 Action extract=delegate{
 try{
 using(var zip=ZipFile.OpenRead(exe)){
 long total=0;
 foreach(var item in zip.Entries)total+=item.Length;
 if(new DriveInfo(Path.GetPathRoot(dir)).AvailableFreeSpace<total+50000000)throw new IOException("디스크 공간이 부족합니다.");
 zip.ExtractToDirectory(dir);
 }
 string target=Path.Combine(dir,"CourseGem.exe");
 if(!test){
 dynamic shell=Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
 foreach(var folder in new[]{Environment.SpecialFolder.DesktopDirectory,Environment.SpecialFolder.Programs}){
 dynamic link=shell.CreateShortcut(Path.Combine(Environment.GetFolderPath(folder),"CourseGem.lnk"));
 link.TargetPath=target;link.WorkingDirectory=dir;link.IconLocation=target+",0";link.Save();
 }
 }
 }catch(Exception e){failure=e;}
 };
 if(test)extract();
 else{
 form.Shown+=delegate{new Thread(new ThreadStart(delegate{extract();form.BeginInvoke(new Action(form.Close));})){ApartmentState=ApartmentState.STA}.Start();};
 Application.Run(form);
 }
 if(failure!=null)throw failure;
 if(!test)Process.Start(Path.Combine(dir,"CourseGem.exe"));
#else
 string dir=AppDomain.CurrentDomain.BaseDirectory;
 var info=new ProcessStartInfo(Path.Combine(dir,"runtime","pythonw.exe"),"local_app.py"){WorkingDirectory=dir,UseShellExecute=false,CreateNoWindow=true};
 info.EnvironmentVariables["HUFS_CODEX"]=Path.Combine(dir,"codex","bin","codex.exe");
 info.EnvironmentVariables["PATH"]=Path.Combine(dir,"runtime")+";"+Path.Combine(dir,"codex","codex-path")+";"+Environment.GetEnvironmentVariable("PATH");
 info.EnvironmentVariables["HF_HUB_OFFLINE"]="1";
 info.EnvironmentVariables["PYTHONUTF8"]="1";
 Process.Start(info);
#endif
 return 0;
 }catch(Exception e){if(args.Length>0)File.WriteAllText("test-error.txt",e.ToString());else MessageBox.Show(e.Message,"CourseGem");return 1;}
 }
}
